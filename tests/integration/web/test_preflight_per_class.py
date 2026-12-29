"""Integration coverage for runtime interpretation-review preflight gates."""

from __future__ import annotations

import asyncio
from dataclasses import replace as replace_dc
from pathlib import Path
from typing import Any

import pytest
import structlog
from sqlalchemy.pool import StaticPool

from elspeth.contracts.composer_interpretation import InterpretationKind
from elspeth.web.config import WebSettings
from elspeth.web.coordination.contracts import SessionOperationKind
from elspeth.web.coordination.lifecycle import SessionOperationLease
from elspeth.web.execution.errors import UnresolvedInterpretationPlaceholderError
from elspeth.web.execution.progress import ProgressBroadcaster
from elspeth.web.execution.service import ExecutionServiceImpl
from elspeth.web.interpretation_state import (
    INTERPRETATION_REQUIREMENTS_KEY,
    SOURCE_AUTHORING_KEY,
)
from elspeth.web.sessions.engine import create_session_engine
from elspeth.web.sessions.protocol import CompositionStateData
from elspeth.web.sessions.schema import initialize_session_schema
from elspeth.web.sessions.service import SessionServiceImpl
from elspeth.web.sessions.telemetry import build_sessions_telemetry
from tests.fixtures.identities import ensure_test_identity
from tests.helpers import execution_custody
from tests.helpers.execution_custody import ExecutionTestCustody
from tests.helpers.secret_audit import scoped_secret_service_without_secrets
from tests.integration.web.conftest import _save_composition_state_with_compose_authority
from tests.unit.web.sessions.session_test_authority import FencedSessionServiceHarness

execution_fixture = execution_custody.execution_fixture


def _settings(tmp_path: Path) -> WebSettings:
    (tmp_path / "runs").mkdir(exist_ok=True)
    return WebSettings(
        data_dir=tmp_path,
        landscape_url=f"sqlite:///{tmp_path}/runs/audit.db",
        composer_max_composition_turns=15,
        composer_context_max_prompt_tokens=200_000,
        composer_max_discovery_turns=10,
        composer_timeout_seconds=85.0,
        composer_rate_limit_per_minute=10,
        shareable_link_signing_key=b"\x00" * 32,
    )


def _session_service() -> SessionServiceImpl:
    engine = create_session_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    initialize_session_schema(engine)
    with engine.begin() as conn:
        ensure_test_identity(conn, identity_id="alice")
    return FencedSessionServiceHarness(
        engine,
        telemetry=build_sessions_telemetry(),
        log=structlog.get_logger("test.preflight_per_class"),
    )


class _UnusedYamlGenerator:
    pass


def _execution_service(
    *, loop: asyncio.AbstractEventLoop, tmp_path: Path, session_service: SessionServiceImpl, execution_fixture: ExecutionTestCustody
) -> ExecutionServiceImpl:
    return execution_fixture.bind(
        ExecutionServiceImpl.for_trained_operator(
            loop=loop,
            broadcaster=ProgressBroadcaster(loop),
            settings=_settings(tmp_path),
            session_service=session_service,
            secret_service=scoped_secret_service_without_secrets(session_service._engine),
            yaml_generator=_UnusedYamlGenerator(),
            telemetry=build_sessions_telemetry(),
            execution_lease_release_registry=execution_fixture.registry(execution_fixture.loop),
        )
    )


def _llm_state_with_options(options: dict[str, Any]) -> CompositionStateData:
    return CompositionStateData(
        sources={
            "source": {
                "plugin": "inline_blob",
                "on_success": "rate",
                "options": {"rows": [{"text": "hello"}]},
                "on_validation_failure": "discard",
            }
        },
        nodes=[
            {
                "id": "rate",
                "node_type": "transform",
                "plugin": "llm",
                "input": "source",
                "on_success": "out",
                "on_error": "quarantine",
                "options": options,
            }
        ],
        edges=[],
        outputs=[
            {
                "name": "out",
                "plugin": "jsonl",
                "options": {},
                "on_write_failure": "discard",
            }
        ],
        metadata_={"name": "Untitled Pipeline", "description": ""},
    )


def _pending_requirement(kind: InterpretationKind, *, user_term: str) -> dict[str, Any]:
    return {
        "id": f"{kind.value}-review",
        "kind": kind.value,
        "user_term": user_term,
        "status": "pending",
        "draft": "draft under review",
        "event_id": None,
        "accepted_value": None,
        "accepted_artifact_hash": None,
        "resolved_prompt_template_hash": None,
    }


async def _seed_and_execute(
    tmp_path: Path, state_data: CompositionStateData, execution_fixture: ExecutionTestCustody
) -> UnresolvedInterpretationPlaceholderError:
    session_service = _session_service()
    session = await session_service.create_session(
        user_id="alice",
        title="interpretation preflight",
        auth_provider_type="local",
    )
    session_id = session.id
    await _save_composition_state_with_compose_authority(
        session_service,
        session_id,
        state_data,
        provenance="session_seed",
    )
    execution_service = _execution_service(
        loop=asyncio.get_running_loop(), tmp_path=tmp_path, session_service=session_service, execution_fixture=execution_fixture
    )
    try:
        lease = await SessionOperationLease.acquire(
            session_service.session_operation_authority,
            session_id=session_id,
            operation_kind=SessionOperationKind.EXECUTE,
            owner_instance_id=session_service.session_operation_owner_instance_id,
            lease_seconds=session_service.session_operation_lease_seconds,
            execution_obligation=execution_service.execution_lease_release_registry.admit(
                session_service.session_operation_authority,
                session_id=session_id,
                owner_instance_id=session_service.session_operation_owner_instance_id,
                lease_seconds=session_service.session_operation_lease_seconds,
            ),
        )
        async with lease:
            with pytest.raises(UnresolvedInterpretationPlaceholderError) as exc_info:
                await execution_service.execute(
                    session_id,
                    session_operation_lease=lease,
                    user_id="alice",
                )
    finally:
        await execution_fixture.shutdown_service(execution_service)
    return exc_info.value


@pytest.mark.asyncio
async def test_execute_rejects_unreviewed_vague_term(tmp_path: Path, execution_fixture: ExecutionTestCustody) -> None:
    exc = await _seed_and_execute(
        tmp_path,
        _llm_state_with_options(
            {
                "prompt_template": "Rate how {{ interpretation: primary colour }} this page is.",
                "model": "stub-model",
            }
        ),
        execution_fixture=execution_fixture,
    )

    # This hand-built fixture skips the mutation-time auto-stager, so the LLM
    # node also surfaces the prompt-template and (because it declares a model)
    # model-choice review sites. Assert the vague_term site this test owns is
    # flagged; the sibling auto-stage sites are expected, not a regression.
    site_pairs = [(site.component_id, site.kind) for site in exc.sites]
    assert ("rate", InterpretationKind.VAGUE_TERM) in site_pairs
    assert {kind for _, kind in site_pairs} <= {
        InterpretationKind.VAGUE_TERM,
        InterpretationKind.LLM_PROMPT_TEMPLATE,
        InterpretationKind.LLM_MODEL_CHOICE,
    }
    assert "{{interpretation:primary colour}}" in str(exc)


@pytest.mark.asyncio
async def test_execute_rejects_unreviewed_invented_source(tmp_path: Path, execution_fixture: ExecutionTestCustody) -> None:
    exc = await _seed_and_execute(
        tmp_path,
        CompositionStateData(
            sources={
                "source": {
                    "plugin": "inline_blob",
                    "on_success": "out",
                    "options": {
                        "rows": [{"url": "https://example.gov.au"}],
                        SOURCE_AUTHORING_KEY: {
                            "modality": "llm_generated",
                            "content_hash": "a" * 64,
                            "review_event_id": None,
                            "resolved_kind": None,
                        },
                        INTERPRETATION_REQUIREMENTS_KEY: [
                            _pending_requirement(
                                InterpretationKind.INVENTED_SOURCE,
                                user_term="source URL list",
                            )
                        ],
                    },
                    "on_validation_failure": "discard",
                }
            },
            nodes=[],
            edges=[],
            outputs=[
                {
                    "name": "out",
                    "plugin": "jsonl",
                    "options": {},
                    "on_write_failure": "discard",
                }
            ],
            metadata_={"name": "Untitled Pipeline", "description": ""},
        ),
        execution_fixture=execution_fixture,
    )

    assert [(site.component_id, site.kind) for site in exc.sites] == [("source", InterpretationKind.INVENTED_SOURCE)]
    assert "invented_source" in str(exc)


@pytest.mark.asyncio
async def test_execute_rejects_unreviewed_llm_prompt_template(tmp_path: Path, execution_fixture: ExecutionTestCustody) -> None:
    exc = await _seed_and_execute(
        tmp_path,
        _llm_state_with_options(
            {
                "prompt_template": "Summarize {{ row.text }} for an operator.",
                "model": "stub-model",
                INTERPRETATION_REQUIREMENTS_KEY: [
                    _pending_requirement(
                        InterpretationKind.LLM_PROMPT_TEMPLATE,
                        user_term="LLM prompt template",
                    )
                ],
            }
        ),
        execution_fixture=execution_fixture,
    )

    # Hand-built fixture (no auto-stager): the declared model also surfaces a
    # model-choice review site. Assert the prompt-template site this test owns
    # is flagged; the model-choice sibling is expected, not a regression.
    site_pairs = [(site.component_id, site.kind) for site in exc.sites]
    assert ("rate", InterpretationKind.LLM_PROMPT_TEMPLATE) in site_pairs
    assert {kind for _, kind in site_pairs} <= {
        InterpretationKind.LLM_PROMPT_TEMPLATE,
        InterpretationKind.LLM_MODEL_CHOICE,
    }
    assert "llm_prompt_template" in str(exc)


@pytest.mark.asyncio
async def test_execute_gate_ignores_persisted_is_valid_true(tmp_path: Path, execution_fixture: ExecutionTestCustody) -> None:
    """FENCE (elspeth-67c6fa691d): /execute must re-derive the strict predicate
    unconditionally — ``materialize_state_for_execution`` runs regardless of
    what ``composition_states.is_valid`` says.

    The persisted row here asserts ``is_valid=True`` (the permissive shape a
    mid-turn authoring-lane writer could produce) while the state still
    carries a pending interpretation review. A future "skip preflight when
    the persisted row is valid" fast path would admit this run and turn the
    two-writers legibility defect into a genuine safety hole; this test must
    fail on any such change.
    """
    state_data = _llm_state_with_options(
        {
            "prompt_template": "Rate how {{ interpretation: primary colour }} this page is.",
            "model": "stub-model",
        }
    )
    exc = await _seed_and_execute(
        tmp_path, replace_dc(state_data, is_valid=True, validation_errors=None), execution_fixture=execution_fixture
    )

    assert ("rate", InterpretationKind.VAGUE_TERM) in [(site.component_id, site.kind) for site in exc.sites]
