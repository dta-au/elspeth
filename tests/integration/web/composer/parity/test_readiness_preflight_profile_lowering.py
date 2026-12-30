"""A profiled multi-query step reaches run submission with the transform default."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch
from uuid import UUID

import pytest

from elspeth.contracts.composer_interpretation import InterpretationChoice, InterpretationKind, InterpretationSurfaceOrigin
from elspeth.contracts.hashing import stable_hash
from elspeth.web.auth.models import UserIdentity
from elspeth.web.composer import yaml_generator as real_yaml_generator
from elspeth.web.composer.interpretation_surfacing import surface_pending_interpretation_reviews_for_state
from elspeth.web.composer.state import CompositionState
from elspeth.web.coordination.contracts import SessionOperationKind
from elspeth.web.coordination.lifecycle import SessionOperationLease
from elspeth.web.execution.fanout_guard import LLM_FANOUT_HIGH_CALL_THRESHOLD, ExecutionFanoutGuardRequired
from elspeth.web.execution.progress import ProgressBroadcaster
from elspeth.web.execution.schemas import ValidationReadiness, ValidationResult
from elspeth.web.execution.service import ExecutionServiceImpl
from elspeth.web.interpretation_state import (
    INTERPRETATION_REQUIREMENTS_KEY,
    PROMPT_SHIELD_USER_TERM,
    prompt_review_anchor_hash_from_options,
)
from elspeth.web.sessions.converters import state_from_record
from elspeth.web.sessions.protocol import CompositionStateData
from elspeth.web.sessions.telemetry import build_sessions_telemetry
from tests.helpers import execution_custody
from tests.helpers.execution_custody import ExecutionTestCustody
from tests.helpers.secret_audit import scoped_secret_service_without_secrets
from tests.integration.web.composer.parity.conftest import PARITY_FIXTURES

execution_fixture = execution_custody.execution_fixture


def _structured_llm_fixture() -> dict[str, Any]:
    for fixture in PARITY_FIXTURES:
        if fixture["class"] == "structured_llm":
            return fixture
    raise AssertionError("structured_llm parity fixture missing")


def _resolve_prompt_template_review(node: dict[str, Any]) -> dict[str, Any]:
    """Mark the auto-staged prompt-template review resolved, as a live run would.

    A real execution resolves every interpretation review before running; the
    committed fixture leaves the ``llm_prompt_template`` review pending. Without
    resolving it, ``materialize_state_for_execution`` short-circuits with an
    interpretation-review error before profile lowering.
    """
    options = dict(node["options"])
    prompt_template = options["prompt_template"]
    # The live resolve path anchors a multi-query node's review to the whole
    # prompt surface (per-query templates + system prompt + node-level
    # template); a bare hash of the node-level prompt_template is not that
    # anchor, and execution refuses it as drift. Single-prompt nodes keep the bare hash.
    surface_anchor = prompt_review_anchor_hash_from_options(options)
    review_anchor = surface_anchor if surface_anchor is not None else stable_hash(prompt_template)
    resolved_reqs = []
    for requirement in options.get(INTERPRETATION_REQUIREMENTS_KEY, ()):
        requirement = dict(requirement)
        if requirement.get("kind") == "llm_prompt_template":
            requirement.update(
                status="resolved",
                event_id=f"prompt-template-accepted:{node['id']}",
                accepted_value=prompt_template,
                resolved_prompt_template_hash=review_anchor,
            )
        resolved_reqs.append(requirement)
    options[INTERPRETATION_REQUIREMENTS_KEY] = resolved_reqs
    return {**node, "options": options}


def _data_from_committed(state: CompositionState) -> CompositionStateData:
    committed = state.to_dict()
    nodes = [_resolve_prompt_template_review(node) if node.get("plugin") == "llm" else node for node in committed["nodes"]]
    return CompositionStateData(
        source=None,
        sources=committed["sources"],
        nodes=nodes,
        edges=committed["edges"],
        outputs=committed["outputs"],
        metadata_=committed["metadata"],
        is_valid=True,
        validation_errors=None,
        composer_meta=None,
    )


def _valid_validation_result() -> ValidationResult:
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


@pytest.mark.asyncio
async def test_committed_profiled_multi_query_llm_passes_readiness_preflight(
    parity_env: Any, execution_fixture: ExecutionTestCustody
) -> None:
    fixture = _structured_llm_fixture()
    committed = parity_env.reference_state(fixture)

    session = await parity_env.sessions.create_session(
        user_id="alice",
        title="readiness preflight profile lowering",
        auth_provider_type="local",
    )
    session_id = session.id
    committed_data = committed.to_dict()
    for source in committed_data["sources"].values():
        path = Path(source["options"]["path"])
        admitted_path = parity_env.data_dir / "blobs" / str(session_id) / path.name
        admitted_path.parent.mkdir(parents=True, exist_ok=True)
        # Keep the separate fanout acknowledgement real with known cardinality.
        admitted_path.write_text(
            "color_name,hex\n" + "blue,#0000ff\n" * (LLM_FANOUT_HIGH_CALL_THRESHOLD + 1),
            encoding="utf-8",
        )
        source["options"]["path"] = str(admitted_path)
    committed = CompositionState.from_dict(committed_data)

    # The authored node retains the profile alias and omits private pacing options.
    assess = next(node for node in committed.to_dict()["nodes"] if node["id"] == "assess_blue")
    assert assess["plugin"] == "llm"
    assert assess["options"].get("profile") == "task-role"
    assert assess["options"].get("queries") is not None
    assert "pool_size" not in assess["options"]
    assert "max_capacity_retry_seconds" not in assess["options"]

    app_state = parity_env.app.state
    session_service = parity_env.sessions
    compose_lease = await SessionOperationLease.acquire(
        session_service.session_operation_authority,
        session_id=session_id,
        operation_kind=SessionOperationKind.COMPOSE,
        owner_instance_id=session_service.session_operation_owner_instance_id,
        lease_seconds=session_service.session_operation_lease_seconds,
    )
    async with compose_lease:
        record = await session_service.save_composition_state(
            session_id,
            _data_from_committed(committed),
            provenance="session_seed",
            session_operation_context=compose_lease.context,
        )
        await surface_pending_interpretation_reviews_for_state(
            state_from_record(record),
            sessions_service=session_service,
            session_id=str(session_id),
            current_state_id=str(record.id),
            surface_origin=InterpretationSurfaceOrigin.COMPOSER_LLM,
            model_identifier=parity_env.composer._model,
            model_version=parity_env.composer._model,
            provider="anthropic",
            composer_skill_hash=parity_env.composer._composer_skill_hash,
            session_operation_context=compose_lease.context,
        )

    [card] = await session_service.list_interpretation_events(session_id, status="pending")
    assert (card.affected_node_id, card.user_term, card.kind) == (
        "assess_blue",
        PROMPT_SHIELD_USER_TERM,
        InterpretationKind.PIPELINE_DECISION,
    )
    await session_service.resolve_interpretation_event(
        session_id=session_id, event_id=card.id, choice=InterpretationChoice.ACCEPTED_AS_DRAFTED, amended_value=None, actor="user:alice"
    )
    record = await session_service.get_current_state(session_id)
    assert record is not None

    loop = asyncio.get_running_loop()
    service = execution_fixture.bind(
        ExecutionServiceImpl(
            loop=loop,
            broadcaster=MagicMock(spec=ProgressBroadcaster),
            settings=app_state.settings,
            session_service=session_service,
            secret_service=scoped_secret_service_without_secrets(app_state.session_engine),
            yaml_generator=real_yaml_generator,
            telemetry=build_sessions_telemetry(),
            blob_service=None,
            plugin_snapshot_factory=lambda user_id: app_state.plugin_snapshot_factory(UserIdentity(user_id=user_id, username=user_id)),
            operator_profile_registry=app_state.operator_profile_registry,
            web_plugin_policy=app_state.web_plugin_policy,
            catalog=app_state.catalog_service,
            execution_lease_release_registry=execution_fixture.registry(execution_fixture.loop),
        )
    )

    # Isolate submission and capture the real execution input without calling Bedrock.
    try:
        with (
            patch("elspeth.web.execution.validation.validate_pipeline", return_value=_valid_validation_result()),
            patch.object(service, "_run_pipeline", return_value=None),
        ):
            # Obtain the independent fanout acknowledgement first.
            fanout_lease = await SessionOperationLease.acquire(
                parity_env.sessions.session_operation_authority,
                session_id=session_id,
                operation_kind=SessionOperationKind.EXECUTE,
                owner_instance_id=parity_env.sessions.session_operation_owner_instance_id,
                lease_seconds=parity_env.sessions.session_operation_lease_seconds,
                execution_obligation=service.execution_lease_release_registry.admit(
                    parity_env.sessions.session_operation_authority,
                    session_id=session_id,
                    owner_instance_id=parity_env.sessions.session_operation_owner_instance_id,
                    lease_seconds=parity_env.sessions.session_operation_lease_seconds,
                ),
            )
            async with fanout_lease:
                with pytest.raises(ExecutionFanoutGuardRequired) as fanout_excinfo:
                    await service.execute(
                        session_id=session_id,
                        session_operation_lease=fanout_lease,
                        user_id="alice",
                    )

            # Re-drive with the fanout ack: the run now clears every readiness gate
            # and reaches submission. This is a fresh request, so it acquires a new
            # exact lease; ownership transfers to ExecutionService on success.
            execute_lease = await SessionOperationLease.acquire(
                parity_env.sessions.session_operation_authority,
                session_id=session_id,
                operation_kind=SessionOperationKind.EXECUTE,
                owner_instance_id=parity_env.sessions.session_operation_owner_instance_id,
                lease_seconds=parity_env.sessions.session_operation_lease_seconds,
                execution_obligation=service.execution_lease_release_registry.admit(
                    parity_env.sessions.session_operation_authority,
                    session_id=session_id,
                    owner_instance_id=parity_env.sessions.session_operation_owner_instance_id,
                    lease_seconds=parity_env.sessions.session_operation_lease_seconds,
                ),
            )
            transferred = False
            try:
                run_id = await service.execute(
                    session_id=session_id,
                    session_operation_lease=execute_lease,
                    user_id="alice",
                    fanout_ack_token=fanout_excinfo.value.guard.ack_token,
                )
                transferred = True
            finally:
                if not transferred:
                    await execute_lease.close()
        assert isinstance(run_id, UUID)
        admitted_run = await session_service.get_run(run_id)
        assert admitted_run.state_id == record.id
        execution_input = await session_service.get_run_execution_input(run_id)
        assert execution_input is not None
        executable = json.loads(execution_input.envelope_json)["executable_config"]
        step = next(t for t in executable["transforms"] if t["name"] == "assess_blue")
        assert step["options"]["provider"] == "bedrock"
        assert step["options"]["queries"]
        assert "max_capacity_retry_seconds" not in step["options"]
    finally:
        await execution_fixture.shutdown_service(service)
