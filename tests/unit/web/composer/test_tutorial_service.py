"""Tests for tutorial run service hardening."""

from __future__ import annotations

import hashlib
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest
from fastapi import HTTPException
from fastapi.routing import APIRoute
from sqlalchemy import select

from elspeth.contracts import CallStatus, CallType, NodeType
from elspeth.contracts.schema import SchemaConfig
from elspeth.core.canonical import stable_hash
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.schema import calls_table, runs_table
from elspeth.web.composer import tutorial_service as tutorial_service_module
from elspeth.web.composer.tutorial_service import (
    TutorialRunIntegrityError,
    _coalesce_run_source_hashes,
    _count_calls_for_run,
    _count_discarded_rows,
    _parse_rows_content,
    _rows_from_artifacts,
    _tutorial_launch_blocker,
)
from elspeth.web.config import WebSettings
from elspeth.web.sessions.protocol import RunRecord, SessionRunStatus
from tests.fixtures.audit_hashing import fake_sha256
from tests.fixtures.landscape import SourceErrors, leader_coordination_token, make_factory, make_landscape_db
from tests.helpers.session_fences import RecordingSessionOperationAuthority


@pytest.fixture
def projection_execution(monkeypatch: pytest.MonkeyPatch) -> None:
    """Projection-only tests stub acquisition; real ownership is tested with SQLite.

    These tests deliberately use a fake execution service and do not claim
    application acquisition or cleanup coverage. The actual consumer tests use
    the production registry, SQL authority and execution service.
    """
    from elspeth.web.coordination.contracts import SessionOperationKind
    from elspeth.web.coordination.lifecycle import SessionOperationLease

    class Obligation:
        completion_required = False

        def assert_business_dispatch(self, context: Any) -> None:
            assert context.operation_kind is SessionOperationKind.EXECUTE

    async def acquire(session_service: Any, registry: Any, *, session_id: Any) -> Any:
        lease = await SessionOperationLease.acquire(
            session_service.session_operation_authority,
            session_id=session_id,
            operation_kind=SessionOperationKind.EXECUTE,
            owner_instance_id=session_service.session_operation_owner_instance_id,
            lease_seconds=session_service.session_operation_lease_seconds,
        )
        return Obligation(), lease

    async def close(lease: Any, *, primary: BaseException | None = None) -> None:
        await lease.close()

    monkeypatch.setattr(tutorial_service_module, "acquire_execute_lease", acquire)
    monkeypatch.setattr(tutorial_service_module, "close_execute_lease_before_transfer", close)


def _make_tutorial_settings(data_dir: Path, **overrides: Any) -> WebSettings:
    values: dict[str, Any] = {
        "data_dir": data_dir,
        "composer_max_composition_turns": 15,
        "composer_context_max_prompt_tokens": 200_000,
        "composer_max_discovery_turns": 10,
        "composer_timeout_seconds": 85.0,
        "composer_rate_limit_per_minute": 10,
        "shareable_link_signing_key": b"\x00" * 32,
    }
    values.update(overrides)
    return WebSettings(**values)


def test_launch_blocker_names_empty_transforms_distinctly() -> None:
    """A committed source→sink pipeline with NO nodes gets its own blocker.

    A source→sink passthrough can be valid composition but lacks the
    transforms required by this tutorial. The launch gate
    rejected it with the generic plugin-set message — indistinguishable from a
    wrong-plugin build. Emptiness is a distinct, actionable state: name it.
    """
    from unittest.mock import MagicMock

    from elspeth.web.catalog.protocol import CatalogService
    from elspeth.web.composer.state import (
        CompositionState,
        OutputSpec,
        PipelineMetadata,
        SourceSpec,
    )
    from elspeth.web.plugin_policy import WebPluginPolicy
    from elspeth.web.plugin_policy.models import PluginAvailabilitySnapshot
    from elspeth.web.plugin_policy.profiles import OperatorProfileRegistry

    state = CompositionState(
        sources={
            "source": SourceSpec(
                plugin="csv",
                on_success="output",
                options={},
                on_validation_failure="discard",
            )
        },
        nodes=(),
        edges=(),
        outputs=(OutputSpec(name="output", plugin="json", options={}, on_write_failure="discard"),),
        metadata=PipelineMetadata(),
        version=1,
    )
    blocker = _tutorial_launch_blocker(
        state=state,
        policy=MagicMock(spec=WebPluginPolicy),
        snapshot=MagicMock(spec=PluginAvailabilitySnapshot),
        tutorial_profile="tutorial-default",
        profile_registry=MagicMock(spec=OperatorProfileRegistry),
        catalog=MagicMock(spec=CatalogService),
    )
    assert blocker is not None
    code, detail = blocker
    assert code == "tutorial_transforms_missing"
    assert "no transform" in detail.lower()


@pytest.mark.parametrize("options", [{}, {"profile": None}, {"profile": "other-profile"}])
def test_launch_blocker_refuses_missing_or_wrong_profile(options: dict[str, object]) -> None:
    from unittest.mock import MagicMock

    from elspeth.web.catalog.protocol import CatalogService
    from elspeth.web.composer.state import CompositionState, NodeSpec, OutputSpec, PipelineMetadata, SourceSpec
    from elspeth.web.dependencies import create_catalog_service
    from elspeth.web.plugin_policy import WebPluginPolicy
    from elspeth.web.plugin_policy.models import PluginAvailabilitySnapshot
    from elspeth.web.plugin_policy.profiles import OperatorProfileRegistry

    snapshot = PluginAvailabilitySnapshot.for_trained_operator(create_catalog_service())
    state = CompositionState(
        sources={"source": SourceSpec(plugin="csv", on_success="in", options={}, on_validation_failure="discard")},
        nodes=tuple(
            NodeSpec(
                id=f"n{index}",
                node_type="transform",
                plugin=plugin,
                input="in",
                on_success="out",
                on_error="discard",
                options=options if plugin == "llm" else {},
                condition=None,
                routes=None,
                fork_to=None,
                branches=None,
                policy=None,
                merge=None,
            )
            for index, plugin in enumerate(("web_scrape", "llm", "field_mapper"))
        ),
        edges=(),
        outputs=(OutputSpec(name="out", plugin="json", options={}, on_write_failure="discard"),),
        metadata=PipelineMetadata(),
        version=1,
    )
    blocker = _tutorial_launch_blocker(
        state=state,
        policy=MagicMock(spec=WebPluginPolicy),
        snapshot=snapshot,
        tutorial_profile="tutorial-default",
        profile_registry=MagicMock(spec=OperatorProfileRegistry),
        catalog=MagicMock(spec=CatalogService),
    )
    assert blocker == ("tutorial_profile_unavailable", "The saved tutorial pipeline does not select the configured tutorial profile.")


def test_launch_blocker_admits_this_deployments_control_transforms() -> None:
    """A control-required deployment can still run the tutorial.

    The AWS scenario module sets prompt_shield/content_safety to
    ``required``, which makes coverage a launch condition. Against a fixed
    three-transform contract that was unsatisfiable in both directions:
    adding the shield tripped ``tutorial_plugin_set``, omitting it tripped
    ``required_control_coverage`` (live: run 06c9ec49, 2026-07-29). The
    contract now admits the control plugins THIS snapshot selected, and
    still rejects any other extra transform.
    """
    from unittest.mock import MagicMock

    from elspeth.contracts.plugin_capabilities import PluginCapability
    from elspeth.web.catalog.protocol import CatalogService
    from elspeth.web.composer.state import (
        CompositionState,
        NodeSpec,
        OutputSpec,
        PipelineMetadata,
        SourceSpec,
    )
    from elspeth.web.plugin_policy import WebPluginPolicy
    from elspeth.web.plugin_policy.models import PluginAvailabilitySnapshot, PluginId
    from elspeth.web.plugin_policy.profiles import OperatorProfileRegistry

    def node(node_id: str, plugin: str, options: dict[str, object] | None = None) -> NodeSpec:
        return NodeSpec(
            id=node_id,
            node_type="transform",
            plugin=plugin,
            input="in",
            on_success="out",
            on_error="discard",
            options=options or {},
            condition=None,
            routes=None,
            fork_to=None,
            branches=None,
            policy=None,
            merge=None,
        )

    def state_with(*plugins: str) -> CompositionState:
        return CompositionState(
            sources={
                "source": SourceSpec(
                    plugin="csv",
                    on_success="in",
                    options={},
                    on_validation_failure="discard",
                )
            },
            nodes=tuple(
                node(f"n{index}", plugin, {"profile": "tutorial-default"} if plugin == "llm" else None)
                for index, plugin in enumerate(plugins)
            ),
            edges=(),
            outputs=(OutputSpec(name="out", plugin="json", options={}, on_write_failure="discard"),),
            metadata=PipelineMetadata(),
            version=1,
        )

    shield = PluginId("transform", "aws_bedrock_prompt_shield")
    snapshot = MagicMock(spec=PluginAvailabilitySnapshot)
    snapshot.selected = ((PluginCapability.PROMPT_SHIELD, shield),)
    # Fail the NEXT gate so a passing plugin-set check is observable without
    # standing up the whole policy stack.
    snapshot.available = frozenset()

    def blocker_for(state: CompositionState) -> tuple[str, str] | None:
        return _tutorial_launch_blocker(
            state=state,
            policy=MagicMock(spec=WebPluginPolicy),
            snapshot=snapshot,
            tutorial_profile="tutorial-default",
            profile_registry=MagicMock(spec=OperatorProfileRegistry),
            catalog=MagicMock(spec=CatalogService),
        )

    with_shield = blocker_for(state_with("web_scrape", "llm", "field_mapper", "aws_bedrock_prompt_shield"))
    assert with_shield is not None and with_shield[0] != "tutorial_plugin_set"

    base_only = blocker_for(state_with("web_scrape", "llm", "field_mapper"))
    assert base_only is not None and base_only[0] != "tutorial_plugin_set"

    # An extra transform this deployment did NOT select for a control is still rejected.
    unrelated = blocker_for(state_with("web_scrape", "llm", "field_mapper", "passthrough"))
    assert unrelated is not None and unrelated[0] == "tutorial_plugin_set"

    # A missing base transform is still rejected.
    incomplete = blocker_for(state_with("web_scrape", "llm"))
    assert incomplete is not None and incomplete[0] == "tutorial_plugin_set"
    assert "field_mapper" in incomplete[1]

    base = state_with("web_scrape", "llm", "field_mapper")
    extra_output = blocker_for(
        replace(
            base,
            outputs=(*base.outputs, OutputSpec(name="failed_rows", plugin="json", options={}, on_write_failure="discard")),
        )
    )
    assert extra_output is not None and extra_output[0] == "tutorial_plugin_set"
    assert "failed_rows" in extra_output[1]
    assert "json" in extra_output[1]


@pytest.mark.asyncio
async def test_tutorial_run_executes_the_exact_state_revision_readiness_approved(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    projection_execution: None,
) -> None:
    approved_state_id = uuid4()
    newer_state_id = uuid4()
    run_id = uuid4()
    session_id = uuid4()
    current_state_reads = 0
    received_state_ids: list[Any] = []
    executed_state_ids: list[Any] = []

    class FakeSessionService:
        session_operation_authority = RecordingSessionOperationAuthority()
        session_operation_owner_instance_id = "tutorial-test-owner"
        session_operation_lease_seconds = 60

        async def get_current_state(self, requested_session_id: Any) -> Any:
            nonlocal current_state_reads
            assert requested_session_id == session_id
            current_state_reads += 1
            state_id = approved_state_id if current_state_reads == 1 else newer_state_id
            return SimpleNamespace(id=state_id)

        async def list_interpretation_events(self, _session_id: Any, *, status: str, composition_state_id: Any) -> list[Any]:
            assert status == "pending"
            assert composition_state_id == approved_state_id
            return []

        async def get_run(self, requested_run_id: Any) -> Any:
            assert requested_run_id == run_id
            return SimpleNamespace(status="cancelled")

    session_service = FakeSessionService()

    class FakeExecutionService:
        async def execute(
            self,
            requested_session_id: Any,
            state_id: Any = None,
            *,
            session_operation_lease: Any = None,
            user_id: str,
            auth_provider_type: str,
        ) -> Any:
            del user_id, auth_provider_type
            if session_operation_lease is not None:
                await session_operation_lease.close()
            assert requested_session_id == session_id
            received_state_ids.append(state_id)
            if state_id is None:
                state_id = (await session_service.get_current_state(session_id)).id
            executed_state_ids.append(state_id)
            return run_id

    async def fake_verify_session_ownership(*_args: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(tutorial_service_module, "verify_session_ownership", fake_verify_session_ownership)
    monkeypatch.setattr(tutorial_service_module, "state_from_committed_record", lambda _record: SimpleNamespace())
    monkeypatch.setattr(tutorial_service_module, "_tutorial_launch_blocker", lambda **_kwargs: None)

    settings = _make_tutorial_settings(tmp_path)
    request = SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(
                settings=settings,
                session_service=session_service,
                execution_service=FakeExecutionService(),
                execution_lease_release_registry=None,
                plugin_snapshot_factory=lambda _user: SimpleNamespace(),
                web_plugin_policy=SimpleNamespace(),
                operator_profile_registry=SimpleNamespace(),
                catalog_service=SimpleNamespace(),
            )
        )
    )

    with pytest.raises(HTTPException) as exc_info:
        await tutorial_service_module.run_tutorial_pipeline(
            request=request,
            user=SimpleNamespace(user_id="tutorial-user"),
            session_id=str(session_id),
        )

    assert exc_info.value.status_code == 409
    assert received_state_ids == [approved_state_id]
    assert executed_state_ids == [approved_state_id]
    assert current_state_reads == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "rows_succeeded"),
    [("failed", 0), ("completed_with_failures", 0), ("empty", 0), ("completed", 0), ("completed_with_failures", 1)],
)
async def test_failed_live_tutorial_run_response_omits_raw_run_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, status: SessionRunStatus, rows_succeeded: int, projection_execution: None
) -> None:
    run_id = uuid4()
    session_id = uuid4()
    state_id = uuid4()
    sentinel_error = "INTERNAL_ROW_VALUE_SHOULD_NOT_LEAVE_TUTORIAL_RESPONSE"

    class FakeExecutionService:
        async def execute(
            self, session_id: Any, state_id: Any = None, *, session_operation_lease: Any = None, user_id: str, auth_provider_type: str
        ) -> Any:
            del session_id, state_id, user_id, auth_provider_type
            if session_operation_lease is not None:
                await session_operation_lease.close()
            return run_id

    class FakeSessionService:
        session_operation_authority = RecordingSessionOperationAuthority()
        session_operation_owner_instance_id = "tutorial-test-owner"
        session_operation_lease_seconds = 60

        async def get_run(self, requested_run_id: Any) -> RunRecord:
            assert requested_run_id == run_id
            now = datetime.now(UTC)
            return RunRecord(
                id=run_id,
                session_id=session_id,
                state_id=state_id,
                status=status,
                started_at=now,
                finished_at=now,
                rows_processed=3 + rows_succeeded if status == "completed_with_failures" else 0,
                rows_succeeded=rows_succeeded,
                rows_failed=3 if status == "completed_with_failures" else 0,
                rows_routed_success=0,
                rows_routed_failure=0,
                rows_quarantined=0,
                error=sentinel_error,
                landscape_run_id=None if status == "failed" else "audited-zero-output-run",
                pipeline_yaml=None,
            )

    request = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(execution_service=FakeExecutionService(), execution_lease_release_registry=None))
    )
    settings = _make_tutorial_settings(tmp_path)
    user = SimpleNamespace(user_id="tutorial-user")

    def project_missing_artifacts(*args: Any, **kwargs: Any) -> Any:
        return _rows_from_artifacts([], data_dir=tmp_path, run_id=str(run_id), session_id=str(session_id))

    monkeypatch.setattr(tutorial_service_module, "_project_live_tutorial_output", project_missing_artifacts)

    if status == "completed" or rows_succeeded > 0:
        with pytest.raises(TutorialRunIntegrityError, match="no row-bearing artifact"):
            await tutorial_service_module._run_live_tutorial(
                request=request,
                user=user,
                session_id=session_id,
                state_id=state_id,
                settings=settings,
                session_service=FakeSessionService(),
            )
        return

    with pytest.raises(HTTPException) as exc_info:
        await tutorial_service_module._run_live_tutorial(
            request=request,
            user=user,
            session_id=session_id,
            state_id=state_id,
            settings=settings,
            session_service=FakeSessionService(),
        )

    assert exc_info.value.status_code == (500 if status == "failed" else 409)
    detail = exc_info.value.detail
    assert detail["error_type"] == "tutorial_live_run_failed"
    assert detail["status"] == status
    if status == "failed":
        assert detail["detail"] == "The tutorial run did not complete successfully."
    else:
        assert detail["run_id"] == str(run_id)
        assert detail["rows_succeeded"] == 0
        assert detail["rows_failed"] == (3 if status == "completed_with_failures" else 0)
        assert "no output rows" in detail["detail"]
    assert sentinel_error not in repr(detail)


@pytest.mark.asyncio
async def test_pending_interpretation_reviews_block_tutorial_run_as_coded_409(tmp_path: Path, projection_execution: None) -> None:
    """An unresolved interpretation review is a coded launch blocker, not a 500.

    A committed llm node can still carry a pending ``llm_prompt_template`` review, so
    ``execution_service.execute`` raised
    ``UnresolvedInterpretationPlaceholderError`` — which the tutorial route
    surfaced as a raw 500 (and the run-turn UI rendered an EMPTY alert for the
    unmapped shape). The run must answer 409 in the ``tutorial_not_ready``
    family with a stable machine code and a user-facing message naming what to
    resolve — and never leak raw site identifiers (planner-authored node ids).
    """
    from elspeth.contracts.composer_interpretation import InterpretationKind
    from elspeth.web.execution.errors import UnresolvedInterpretationPlaceholderError
    from elspeth.web.interpretation_state import InterpretationReviewSite

    session_id = uuid4()

    class FakeExecutionService:
        async def execute(
            self, session_id: Any, state_id: Any = None, *, session_operation_lease: Any = None, user_id: str, auth_provider_type: str
        ) -> Any:
            del session_id, state_id, user_id, auth_provider_type
            if session_operation_lease is not None:
                await session_operation_lease.close()
            raise UnresolvedInterpretationPlaceholderError(
                sites=(
                    InterpretationReviewSite(
                        component_id="summarize_page_SENTINEL_NODE_ID",
                        component_type="transform",
                        user_term="llm_prompt_template:summarize_page_SENTINEL_NODE_ID",
                        kind=InterpretationKind.LLM_PROMPT_TEMPLATE,
                    ),
                ),
            )

    request = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(execution_service=FakeExecutionService(), execution_lease_release_registry=None))
    )
    settings = _make_tutorial_settings(tmp_path)
    user = SimpleNamespace(user_id="tutorial-user")

    with pytest.raises(HTTPException) as exc_info:
        await tutorial_service_module._run_live_tutorial(
            request=request,
            user=user,
            session_id=session_id,
            state_id=uuid4(),
            settings=settings,
            session_service=SimpleNamespace(
                session_operation_authority=RecordingSessionOperationAuthority(),
                session_operation_owner_instance_id="tutorial-test-owner",
                session_operation_lease_seconds=60,
            ),
        )

    assert exc_info.value.status_code == 409
    detail = exc_info.value.detail
    assert detail["error_type"] == "tutorial_not_ready"
    assert detail["code"] == "tutorial_interpretations_pending"
    assert "review" in detail["detail"].lower()
    assert "SENTINEL_NODE_ID" not in repr(detail)


@pytest.mark.asyncio
async def test_tutorial_route_projects_real_pdf_validation_as_422(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, projection_execution: None
) -> None:
    from elspeth.contracts.enums import CreationModality
    from elspeth.web.composer import tutorial_run_routes
    from elspeth.web.composer import yaml_generator as composer_yaml_generator
    from elspeth.web.composer.tutorial_models import TutorialRunRequest
    from elspeth.web.execution import routes as execution_routes
    from elspeth.web.execution.errors import PipelineValidationError
    from elspeth.web.execution.validation import validate_pipeline_for_trained_operator
    from tests.unit.web.execution.test_inline_blob_prompt_surface_readiness import _BLOB_ID, _SESSION_ID, _record, _state

    state = _state(tmp_path, "prompt_template")
    record = replace(_record(CreationModality.VERBATIM), mime_type="application/pdf")
    result = validate_pipeline_for_trained_operator(
        state,
        SimpleNamespace(data_dir=tmp_path),
        composer_yaml_generator,
        blob_get_metadata=lambda blob_id: record if blob_id == _BLOB_ID else None,
        blob_get_content=lambda _blob_id: (_ for _ in ()).throw(AssertionError("PDF content read")),
        session_id=str(_SESSION_ID),
    )
    assert "inline_blob_not_text" in {error.error_code for error in result.errors}
    validation_error = PipelineValidationError(errors=tuple(result.errors), readiness=result.readiness)

    class FakeExecutionService:
        async def execute(self, _session_id: Any, _state_id: Any = None, **_kwargs: Any) -> Any:
            raise validation_error

    session_service = SimpleNamespace(
        session_operation_authority=RecordingSessionOperationAuthority(),
        session_operation_owner_instance_id="tutorial-test-owner",
        session_operation_lease_seconds=60,
    )
    settings = _make_tutorial_settings(tmp_path)

    async def run_pipeline(*, request: Any, user: Any, session_id: str) -> Any:
        return await tutorial_service_module._run_live_tutorial(
            request=request,
            user=user,
            session_id=uuid4(),
            state_id=uuid4(),
            settings=settings,
            session_service=session_service,
        )

    monkeypatch.setattr(tutorial_run_routes, "run_tutorial_pipeline", run_pipeline)
    execution_service = FakeExecutionService()
    app = SimpleNamespace(
        state=SimpleNamespace(
            execution_service=execution_service,
            execution_lease_release_registry=None,
            settings=settings,
        )
    )
    route = next(
        route
        for route in tutorial_run_routes.create_tutorial_run_router().routes
        if isinstance(route, APIRoute) and route.path == "/api/tutorial/run"
    )
    response: HTTPException | None = None
    try:
        await route.endpoint(
            body=TutorialRunRequest(session_id=uuid4()),
            request=SimpleNamespace(app=app),
            user=SimpleNamespace(user_id="tutorial-user"),
            rate_limiter=SimpleNamespace(check=lambda _user_id: _async_noop()),
        )
    except HTTPException as exc:
        response = exc
    except PipelineValidationError:
        response = None

    async def verify_ownership(*_args: Any) -> None:
        return None

    async def acquire_lease(*_args: Any, **_kwargs: Any) -> tuple[Any, Any]:
        obligation = SimpleNamespace(completion_required=False, assert_business_dispatch=lambda _context: None)
        return obligation, SimpleNamespace(context=object())

    async def close_lease(*_args: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(execution_routes, "verify_session_ownership", verify_ownership)
    monkeypatch.setattr(execution_routes, "acquire_execute_lease", acquire_lease)
    monkeypatch.setattr(execution_routes, "_close_execute_lease_before_transfer", close_lease)
    execute_route = next(
        route
        for route in execution_routes.create_execution_router().routes
        if isinstance(route, APIRoute) and route.path == "/api/sessions/{session_id}/execute"
    )
    ordinary_response: HTTPException | None = None
    try:
        await execute_route.endpoint(
            session_id=uuid4(),
            request=SimpleNamespace(app=app),
            user=SimpleNamespace(user_id="tutorial-user"),
            state_id=None,
            execute_request=None,
            service=execution_service,
            session_service=session_service,
        )
    except HTTPException as exc:
        ordinary_response = exc
    assert response is not None, "tutorial route did not project the validation failure"
    assert ordinary_response is not None, "ordinary execute route did not project the validation failure"
    assert response.status_code == ordinary_response.status_code == 422
    assert response.detail == ordinary_response.detail
    detail: Any = response.detail
    assert isinstance(detail, dict)
    assert detail["errors"][0]["error_code"] == "inline_blob_not_text"
    assert detail["errors"][0]["suggestion"]


async def _async_noop() -> None:
    return None


@pytest.mark.asyncio
async def test_readiness_refuses_pending_interpretations_before_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    session_id = uuid4()
    state_id = uuid4()

    class FakeSessionService:
        async def get_current_state(self, requested_session_id: Any) -> Any:
            assert requested_session_id == session_id
            return SimpleNamespace(id=state_id)

        async def list_interpretation_events(self, requested_session_id: Any, *, status: str, composition_state_id: Any) -> list[Any]:
            assert requested_session_id == session_id
            assert status == "pending"
            assert composition_state_id == state_id
            return [SimpleNamespace(id=uuid4())]

    monkeypatch.setattr(tutorial_service_module, "state_from_committed_record", lambda _record: SimpleNamespace())
    monkeypatch.setattr(tutorial_service_module, "_tutorial_launch_blocker", lambda **_kwargs: None)
    request = SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(
                plugin_snapshot_factory=lambda _user: SimpleNamespace(),
                web_plugin_policy=SimpleNamespace(),
                operator_profile_registry=SimpleNamespace(),
                catalog_service=SimpleNamespace(),
            )
        )
    )

    with pytest.raises(HTTPException) as caught:
        await tutorial_service_module._require_tutorial_launch_readiness(
            request=request,
            user=SimpleNamespace(user_id="tutorial-user"),
            session_id=session_id,
            settings=_make_tutorial_settings(tmp_path),
            session_service=FakeSessionService(),
        )

    assert caught.value.status_code == 409
    assert caught.value.detail["code"] == "tutorial_interpretations_pending"


@pytest.mark.asyncio
async def test_cancelled_live_tutorial_run_returns_409_with_machine_code(tmp_path: Path, projection_execution: None) -> None:
    """A run that terminates ``cancelled`` is a deliberate user action, not a
    failure: the route must answer 409 with the stable machine code
    ``tutorial_run_cancelled`` (the frontend switches on it), never the
    generic ``tutorial_live_run_failed`` 500."""
    run_id = uuid4()
    session_id = uuid4()
    state_id = uuid4()

    class FakeExecutionService:
        async def execute(
            self, session_id: Any, state_id: Any = None, *, session_operation_lease: Any = None, user_id: str, auth_provider_type: str
        ) -> Any:
            del session_id, state_id, user_id, auth_provider_type
            if session_operation_lease is not None:
                await session_operation_lease.close()
            return run_id

    class FakeSessionService:
        session_operation_authority = RecordingSessionOperationAuthority()
        session_operation_owner_instance_id = "tutorial-test-owner"
        session_operation_lease_seconds = 60

        async def get_run(self, requested_run_id: Any) -> RunRecord:
            assert requested_run_id == run_id
            now = datetime.now(UTC)
            return RunRecord(
                id=run_id,
                session_id=session_id,
                state_id=state_id,
                status="cancelled",
                started_at=now,
                finished_at=now,
                rows_processed=0,
                rows_succeeded=0,
                rows_failed=0,
                rows_routed_success=0,
                rows_routed_failure=0,
                rows_quarantined=0,
                error=None,
                landscape_run_id=None,
                pipeline_yaml=None,
            )

    request = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(execution_service=FakeExecutionService(), execution_lease_release_registry=None))
    )
    settings = _make_tutorial_settings(tmp_path)
    user = SimpleNamespace(user_id="tutorial-user")

    with pytest.raises(HTTPException) as exc_info:
        await tutorial_service_module._run_live_tutorial(
            request=request,
            user=user,
            session_id=session_id,
            state_id=state_id,
            settings=settings,
            session_service=FakeSessionService(),
        )

    assert exc_info.value.status_code == 409
    detail = exc_info.value.detail
    assert detail["error_type"] == "tutorial_run_cancelled"


@pytest.mark.asyncio
async def test_live_tutorial_wait_uses_transport_ceiling_minus_headroom(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    projection_execution: None,
) -> None:
    """The tutorial POST must outlive one slow LLM call without racing the proxy."""
    captured_timeout: list[float | None] = []

    class FakeExecutionService:
        async def execute(
            self, session_id: Any, state_id: Any = None, *, session_operation_lease: Any = None, user_id: str, auth_provider_type: str
        ) -> Any:
            del session_id, state_id, user_id, auth_provider_type
            if session_operation_lease is not None:
                await session_operation_lease.close()
            return "run-1"

    async def fake_wait_for_terminal_run(
        session_service: Any,
        requested_run_id: Any,
        *,
        timeout_seconds: float | None = None,
    ) -> Any:
        del session_service
        assert requested_run_id == "run-1"
        captured_timeout.append(timeout_seconds)
        return SimpleNamespace(status="cancelled")

    monkeypatch.setattr(tutorial_service_module, "_wait_for_terminal_run", fake_wait_for_terminal_run)
    request = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(execution_service=FakeExecutionService(), execution_lease_release_registry=None))
    )
    settings = _make_tutorial_settings(
        tmp_path,
        composer_timeout_seconds=120.0,
        composer_transport_idle_ceiling_seconds=300.0,
        composer_transport_headroom_seconds=30.0,
    )
    user = SimpleNamespace(user_id="tutorial-user")

    with pytest.raises(HTTPException, match="409"):
        await tutorial_service_module._run_live_tutorial(
            request=request,
            user=user,
            session_id="session-1",
            state_id=uuid4(),
            settings=settings,
            session_service=SimpleNamespace(
                session_operation_authority=RecordingSessionOperationAuthority(),
                session_operation_owner_instance_id="tutorial-test-owner",
                session_operation_lease_seconds=60,
            ),
        )

    assert captured_timeout == [270.0]


def test_count_calls_for_run_counts_only_llm_calls() -> None:
    db = make_landscape_db()
    factory = make_factory(db)
    schema_config = SchemaConfig.from_dict({"mode": "observed"})
    run_id = "run-llm-count"
    factory.run_lifecycle.begin_run(config={}, canonical_version="v1", run_id=run_id)
    coordination = leader_coordination_token(factory, run_id)
    source_node = factory.data_flow.register_node(
        coordination_token=coordination,
        plugin_name="inline_blob",
        node_type=NodeType.SOURCE,
        plugin_version="1.0",
        config={},
        schema_config=schema_config,
    )
    transform_node = factory.data_flow.register_node(
        coordination_token=coordination,
        plugin_name="llm_rate",
        node_type=NodeType.TRANSFORM,
        plugin_version="1.0",
        config={},
        schema_config=schema_config,
    )
    _row, token = factory.data_flow.create_row_with_token(
        coordination_token=coordination,
        source_node_id=source_node.node_id,
        row_index=0,
        source_row_index=0,
        ingest_sequence=0,
        data={"url": "https://example.gov"},
    )
    state = factory.execution.record_completed_node_state(
        token_id=token.token_id,
        node_id=transform_node.node_id,
        coordination_token=coordination,
        step_index=1,
        input_data={"url": "https://example.gov"},
        output_data={"rating": 5},
        duration_ms=1.0,
    )
    operation = factory.execution.begin_operation(
        coordination_token=coordination,
        node_id=source_node.node_id,
        operation_type="source_load",
    )

    def insert_call(call_id: str, *, call_type: CallType, state_id: str | None = None, operation_id: str | None = None) -> None:
        with db.write_connection() as conn:
            conn.execute(
                calls_table.insert().values(
                    effect_class="paid",
                    settled_at=datetime.now(UTC),
                    call_id=call_id,
                    state_id=state_id,
                    operation_id=operation_id,
                    call_index=0 if call_type is CallType.LLM else 1,
                    call_type=call_type.value,
                    status=CallStatus.SUCCESS.value,
                    request_hash=fake_sha256(f"{call_id}-request"),
                    response_hash=fake_sha256(f"{call_id}-response"),
                    created_at=datetime.now(UTC),
                )
            )

    insert_call("state-llm", call_type=CallType.LLM, state_id=state.state_id)
    insert_call("state-http", call_type=CallType.HTTP, state_id=state.state_id)
    insert_call("operation-llm", call_type=CallType.LLM, operation_id=operation.operation_id)
    insert_call("operation-sql", call_type=CallType.SQL, operation_id=operation.operation_id)

    with db.connection() as conn:
        assert _count_calls_for_run(conn, run_id) == 2


def test_count_discarded_rows_counts_only_discard_destination() -> None:
    """_count_discarded_rows counts validation_errors whose destination is the
    'discard' sentinel, NOT quarantine-to-a-sink rows (which have a visible
    destination). This is what the tutorial UX surfaces so source-dropped rows
    are not silently invisible."""
    from elspeth.contracts.schema import SchemaConfig

    db = make_landscape_db()
    factory = make_factory(db)
    run_id = "run-discard-count"
    factory.run_lifecycle.begin_run(config={}, canonical_version="v1", run_id=run_id)
    coordination = leader_coordination_token(factory, run_id)
    factory.data_flow.register_node(
        coordination_token=coordination,
        plugin_name="csv",
        node_type=NodeType.SOURCE,
        plugin_version="1.0",
        config={},
        node_id="source-0",
        schema_config=SchemaConfig.from_dict({"mode": "observed"}),
    )
    for i in range(2):
        SourceErrors(factory.data_flow).record(
            coordination_token=coordination,
            node_id="source-0",
            row_data={"i": i},
            error="comma split the row",
            schema_mode="parse",
            destination="discard",
        )
    # A quarantined-to-a-sink row must NOT be counted as discarded.
    SourceErrors(factory.data_flow).record(
        coordination_token=coordination,
        node_id="source-0",
        row_data={"i": 99},
        error="bad value",
        schema_mode="parse",
        destination="quarantine_sink",
    )

    with db.connection() as conn:
        assert _count_discarded_rows(conn, run_id) == 2

    other = "run-clean"
    factory.run_lifecycle.begin_run(config={}, canonical_version="v1", run_id=other)
    with db.connection() as conn:
        assert _count_discarded_rows(conn, other) == 0


def test_projection_opens_landscape_via_gated_factory(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    landscape_url = f"sqlite:///{tmp_path / 'tutorial-landscape.db'}"
    seed_db = LandscapeDB(landscape_url)
    factory = make_factory(seed_db)
    landscape_run_id = "tutorial-landscape-run"
    factory.run_lifecycle.begin_run(config={}, canonical_version="v1", run_id=landscape_run_id)
    coordination = leader_coordination_token(factory, landscape_run_id)
    source = factory.data_flow.register_node(
        coordination_token=coordination,
        plugin_name="csv",
        node_type=NodeType.SOURCE,
        plugin_version="1.0",
        config={},
        schema_config=SchemaConfig.from_dict({"mode": "observed"}),
    )
    factory.data_flow.create_row_with_token(
        coordination_token=coordination,
        source_node_id=source.node_id,
        row_index=0,
        source_row_index=0,
        ingest_sequence=0,
        data={"title": "bounded source row"},
    )
    seed_db.close()

    settings = _make_tutorial_settings(
        tmp_path,
        deployment_target="default",
        landscape_url=landscape_url,
    )
    opened_with: list[WebSettings] = []
    from elspeth.web.landscape_access import open_landscape_db as real_open_landscape_db

    def _spy_open_landscape_db(candidate: WebSettings) -> LandscapeDB:
        opened_with.append(candidate)
        return real_open_landscape_db(candidate)

    monkeypatch.setattr(tutorial_service_module, "open_landscape_db", _spy_open_landscape_db)
    monkeypatch.setattr(
        tutorial_service_module,
        "_rows_from_artifacts",
        lambda *args, **kwargs: [{"title": "bounded projection"}],
    )

    projection = tutorial_service_module._project_live_tutorial_output(
        settings,
        run_id="web-run-id",
        landscape_run_id=landscape_run_id,
        session_id="session-id",
    )

    assert opened_with == [settings]
    assert projection.output.rows == ({"title": "bounded projection"},)
    with LandscapeDB.from_url(landscape_url, create_tables=False) as persisted_db, persisted_db.connection() as conn:
        persisted = conn.execute(
            select(runs_table.c.llm_call_count, runs_table.c.seeded_from_cache, runs_table.c.cache_key).where(
                runs_table.c.run_id == landscape_run_id
            )
        ).one()
    # A live run has no final call count until completion; projection must not
    # finalize or mark it as a cache replay as a side effect of reading it.
    assert persisted == (None, False, None)


def test_coalesce_run_source_hashes_aggregates_row_hashes() -> None:
    hashes = ("a" * 64, "b" * 64)

    assert _coalesce_run_source_hashes(hashes, run_id="run-1") == stable_hash({"source_data_hashes": list(hashes)})


# --- _parse_rows_content / _rows_from_artifacts ------------------------------
# Tier-1 audit invariant: row-parsing distinguishes three failure modes, none
# of which may be silently coalesced into ``[]``:
#   1. file format is not a recognised row format → ``None`` (caller skips)
#   2. file IS a row format but content is structurally corrupt → raise
#   3. file IS a row format and parses cleanly → return rows (possibly empty)


def _read(path: Path) -> bytes:
    return path.read_bytes()


def test_parse_rows_content_returns_none_for_unrecognised_suffix(tmp_path: Path) -> None:
    """An auxiliary artifact (.txt, .parquet, .log) is not a row format.

    Returning ``None`` lets ``_rows_from_artifacts`` cleanly skip it and try
    the next artifact, instead of silently treating "I can't read this" as
    "this had zero rows" — which would shadow Tier-1 corruption behind the
    misleading "no readable file artifact with rows" message.
    """
    for name, content in [("notes.txt", "freeform text"), ("dump.parquet", b"\x00\x01")]:
        path = tmp_path / name
        if isinstance(content, bytes):
            path.write_bytes(content)
        else:
            path.write_text(content, encoding="utf-8")
        assert _parse_rows_content(path, _read(path)) is None, f"{name}: non-row format must return None, not []"


def test_parse_rows_content_raises_for_json_scalar_or_null(tmp_path: Path) -> None:
    """A .json artifact whose top-level is a scalar/null is structurally corrupt.

    The prior implementation fell through and returned [] — Tier-1 corruption
    presented to the operator as "the run finished with no rows".
    """
    for label, content in [
        ("null", "null"),
        ("integer", "42"),
        ("string", '"a string"'),
        ("boolean", "true"),
    ]:
        path = tmp_path / f"output_{label}.json"
        path.write_text(content, encoding="utf-8")
        with pytest.raises(TutorialRunIntegrityError, match="JSON top-level"):
            _parse_rows_content(path, _read(path))


def test_parse_rows_content_parses_csv_and_returns_rows(tmp_path: Path) -> None:
    path = tmp_path / "rows.csv"
    path.write_text("url,rating\nato.gov.au,5\ndata.gov.au,4\n", encoding="utf-8")
    rows = _parse_rows_content(path, _read(path))
    assert rows == [{"url": "ato.gov.au", "rating": "5"}, {"url": "data.gov.au", "rating": "4"}]


def test_parse_rows_content_parses_json_list_of_objects(tmp_path: Path) -> None:
    path = tmp_path / "rows.json"
    path.write_text('[{"url": "ato.gov.au", "rating": 5}, {"url": "data.gov.au", "rating": 4}]', encoding="utf-8")
    rows = _parse_rows_content(path, _read(path))
    assert rows == [{"url": "ato.gov.au", "rating": 5}, {"url": "data.gov.au", "rating": 4}]


def test_parse_rows_content_parses_empty_csv_as_empty_rows(tmp_path: Path) -> None:
    """A header-only CSV legitimately yields zero rows — that is not corruption."""
    path = tmp_path / "empty.csv"
    path.write_text("url,rating\n", encoding="utf-8")
    rows = _parse_rows_content(path, _read(path))
    assert rows == []  # legitimate empty result, distinct from "couldn't parse"


def _fake_artifact(
    artifact_id: str,
    path_or_uri: str,
    artifact_type: str = "file",
    *,
    content_hash: str | None = None,
    size_bytes: int | None = None,
) -> Any:
    from types import SimpleNamespace

    fs_path = Path(path_or_uri.removeprefix("file://"))
    if content_hash is None and fs_path.exists():
        content_hash = hashlib.sha256(fs_path.read_bytes()).hexdigest()
    if size_bytes is None and fs_path.exists():
        size_bytes = fs_path.stat().st_size
    return SimpleNamespace(
        artifact_id=artifact_id,
        artifact_type=artifact_type,
        path_or_uri=path_or_uri,
        content_hash=content_hash or "0" * 64,
        size_bytes=0 if size_bytes is None else size_bytes,
    )


def test_rows_from_artifacts_skips_auxiliary_and_returns_row_artifact_rows(tmp_path: Path) -> None:
    """A run that emits a debug .txt log AND a rows .csv must return the .csv rows.

    Auxiliary artifacts (.txt, .log) must be skipped without crashing the
    projection — only row-format artifacts contribute to the row sequence.
    """
    outputs = tmp_path / "outputs" / "sess-t"
    outputs.mkdir(parents=True)
    aux = outputs / "debug.txt"
    aux.write_text("composer chain trace", encoding="utf-8")
    rows_file = outputs / "rows.csv"
    rows_file.write_text("url,rating\nato.gov.au,5\n", encoding="utf-8")

    artifacts = [
        _fake_artifact("aux-1", str(aux)),
        _fake_artifact("rows-1", str(rows_file)),
    ]

    rows = _rows_from_artifacts(artifacts, data_dir=tmp_path, run_id="run-aux", session_id="sess-t")
    assert rows == [{"url": "ato.gov.au", "rating": "5"}]


def test_rows_from_artifacts_skips_auxiliary_before_reading_bytes(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    outputs = tmp_path / "outputs" / "sess-t"
    outputs.mkdir(parents=True)
    aux = outputs / "debug.bin"
    aux.write_bytes(b"x" * 1024)
    rows_file = outputs / "rows.csv"
    rows_file.write_text("url,rating\nato.gov.au,5\n", encoding="utf-8")
    artifacts = [
        _fake_artifact("aux-1", str(aux)),
        _fake_artifact("rows-1", str(rows_file)),
    ]
    original_open = Path.open

    def guarded_open(path: Path, *args: Any, **kwargs: Any):
        if path == aux:
            raise AssertionError("auxiliary artifact should be skipped before byte reads")
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", guarded_open)

    rows = _rows_from_artifacts(artifacts, data_dir=tmp_path, run_id="run-aux-skip", session_id="sess-t")

    assert rows == [{"url": "ato.gov.au", "rating": "5"}]


def test_rows_from_artifacts_skips_legacy_percent_encoded_suffix_auxiliary_before_reading_bytes(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    outputs = tmp_path / "outputs" / "sess-t"
    outputs.mkdir(parents=True)
    legacy_aux = outputs / "debug%2Ecsv"
    decoded_decoy = outputs / "debug.csv"
    legacy_aux.write_bytes(b"x" * 1024)
    decoded_decoy.write_text("url,rating\ndecoy.example,1\n", encoding="utf-8")
    rows_file = outputs / "rows.csv"
    rows_file.write_text("url,rating\nato.gov.au,5\n", encoding="utf-8")
    artifacts = [
        _fake_artifact("aux-legacy", f"file://{outputs}/debug%2Ecsv"),
        _fake_artifact("rows-1", str(rows_file)),
    ]
    original_open = Path.open

    def guarded_open(path: Path, *args: Any, **kwargs: Any):
        if path in {legacy_aux, decoded_decoy}:
            raise AssertionError("legacy percent-suffix auxiliary artifact should be skipped before byte reads")
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", guarded_open)

    rows = _rows_from_artifacts(artifacts, data_dir=tmp_path, run_id="run-percent-aux-skip", session_id="sess-t")

    assert rows == [{"url": "ato.gov.au", "rating": "5"}]


def test_rows_from_artifacts_uses_legacy_raw_percent_candidate_when_it_matches_audit(tmp_path: Path) -> None:
    outputs = tmp_path / "outputs" / "sess-t"
    outputs.mkdir(parents=True)
    legacy_raw_file = outputs / "results%3Ftoken=literal.csv"
    decoded_decoy = outputs / "results?token=literal.csv"
    audited_bytes = b"url,rating\nraw.example,5\n"
    legacy_raw_file.write_bytes(audited_bytes)
    decoded_decoy.write_bytes(b"url,rating\ndecoded.example,1\n")
    artifacts = [
        _fake_artifact(
            "rows-legacy",
            f"file://{outputs}/results%3Ftoken=literal.csv",
            content_hash=hashlib.sha256(audited_bytes).hexdigest(),
            size_bytes=len(audited_bytes),
        )
    ]

    rows = _rows_from_artifacts(artifacts, data_dir=tmp_path, run_id="run-legacy", session_id="sess-t")

    assert rows == [{"url": "raw.example", "rating": "5"}]


def test_rows_from_artifacts_parses_verified_bytes_when_file_changes_after_verification(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    outputs = tmp_path / "outputs" / "sess-t"
    outputs.mkdir(parents=True)
    rows_file = outputs / "rows.csv"
    audited_bytes = b"url,rating\nato.gov.au,5\n"
    rows_file.write_bytes(audited_bytes)
    artifacts = [
        _fake_artifact(
            "rows-1",
            str(rows_file),
            content_hash=hashlib.sha256(audited_bytes).hexdigest(),
            size_bytes=len(audited_bytes),
        )
    ]
    real_parse_rows_content = tutorial_service_module._parse_rows_content

    def tampering_parse_rows_content(path: Path, content: bytes) -> list[dict[str, Any]] | None:
        path.write_text("url,rating\ntampered.example,1\n", encoding="utf-8")
        return real_parse_rows_content(path, content)

    monkeypatch.setattr(tutorial_service_module, "_parse_rows_content", tampering_parse_rows_content)

    rows = _rows_from_artifacts(artifacts, data_dir=tmp_path, run_id="run-snapshot", session_id="sess-t")

    assert rows == [{"url": "ato.gov.au", "rating": "5"}]
    assert rows_file.read_text(encoding="utf-8") == "url,rating\ntampered.example,1\n"


def test_rows_from_artifacts_distinguishes_no_row_format_from_all_empty(tmp_path: Path) -> None:
    """The 'no row-bearing artifact found' message must name the recognised formats.

    Operator action differs between 'pipeline emitted .parquet but we can't
    read parquet' and 'pipeline emitted rows.csv but it was empty' — the
    prior implementation collapsed both into a single misleading message.
    """
    outputs = tmp_path / "outputs" / "sess-t"
    outputs.mkdir(parents=True)
    only_aux = outputs / "summary.txt"
    only_aux.write_text("freeform", encoding="utf-8")
    artifacts = [_fake_artifact("aux-1", str(only_aux))]

    with pytest.raises(TutorialRunIntegrityError, match="no row-bearing artifact"):
        _rows_from_artifacts(artifacts, data_dir=tmp_path, run_id="run-only-aux", session_id="sess-t")


def test_rows_from_artifacts_raises_when_all_row_artifacts_yield_zero_rows(tmp_path: Path) -> None:
    outputs = tmp_path / "outputs" / "sess-t"
    outputs.mkdir(parents=True)
    empty = outputs / "empty.csv"
    empty.write_text("url,rating\n", encoding="utf-8")
    artifacts = [_fake_artifact("rows-1", str(empty))]

    with pytest.raises(TutorialRunIntegrityError, match="yielded zero rows"):
        _rows_from_artifacts(artifacts, data_dir=tmp_path, run_id="run-empty", session_id="sess-t")
