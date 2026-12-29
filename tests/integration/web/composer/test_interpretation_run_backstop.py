from __future__ import annotations

import asyncio
import json
from pathlib import Path
from unittest.mock import patch
from uuid import UUID, uuid4

import pytest
import structlog
from sqlalchemy.pool import StaticPool

from elspeth.contracts.composer_interpretation import (
    InterpretationChoice,
    InterpretationKind,
)
from elspeth.web.composer import yaml_generator as real_yaml_generator
from elspeth.web.composer.service import ComposerAvailability, ComposerServiceImpl
from elspeth.web.composer.state import (
    CompositionState,
    EdgeSpec,
    NodeSpec,
    OutputSpec,
    PipelineMetadata,
    SourceSpec,
)
from elspeth.web.config import WebSettings
from elspeth.web.coordination.contracts import SessionOperationKind
from elspeth.web.coordination.lifecycle import SessionOperationLease
from elspeth.web.execution.errors import UnresolvedInterpretationPlaceholderError
from elspeth.web.execution.progress import ProgressBroadcaster
from elspeth.web.execution.secret_guard import ExecutionSecretApprovalRequired
from elspeth.web.execution.service import ExecutionServiceImpl
from elspeth.web.interpretation_state import INTERPRETATION_REQUIREMENTS_KEY
from elspeth.web.secrets.server_store import ServerSecretStore
from elspeth.web.secrets.service import ScopedSecretResolver, WebSecretService
from elspeth.web.secrets.user_store import UserSecretStore
from elspeth.web.secrets.wiring_policy import SecretWiringRuleSettings
from elspeth.web.sessions.engine import create_session_engine
from elspeth.web.sessions.protocol import CompositionStateData
from elspeth.web.sessions.schema import initialize_session_schema
from elspeth.web.sessions.service import SessionServiceImpl
from elspeth.web.sessions.telemetry import build_sessions_telemetry
from tests.fixtures.identities import ensure_test_identity
from tests.helpers import execution_custody
from tests.helpers.execution_custody import ExecutionTestCustody
from tests.helpers.prompt_review import reviewed_anchor_kwargs
from tests.helpers.secret_audit import recorded_scoped_secret_accesses
from tests.integration.web.conftest import _save_composition_state_with_compose_authority
from tests.unit.web.sessions.session_test_authority import FencedSessionServiceHarness

execution_fixture = execution_custody.execution_fixture


@pytest.fixture
def engine():
    eng = create_session_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    initialize_session_schema(eng)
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


@pytest.fixture
def secret_resolver(engine, monkeypatch: pytest.MonkeyPatch) -> ScopedSecretResolver:
    """Use the real scoped resolver so durable admission pins the fingerprint."""
    monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "run-backstop-fingerprint")
    monkeypatch.setenv("RUN_BACKSTOP_PROVIDER_KEY", "fixture-provider-material")
    service = WebSecretService(
        user_store=UserSecretStore(engine=engine, master_key="run-backstop-test-master-key-32chars"),
        server_store=ServerSecretStore(allowlist=("RUN_BACKSTOP_PROVIDER_KEY",)),
    )
    return ScopedSecretResolver(
        service,
        auth_provider_type="local",
        secret_recorder_factory=recorded_scoped_secret_accesses,
    )


@pytest.fixture(autouse=True)
def _force_available(monkeypatch: pytest.MonkeyPatch) -> None:
    def _available(*, model: str, **_kwargs: object) -> ComposerAvailability:
        return ComposerAvailability(available=True, model=model, provider="anthropic")

    monkeypatch.setattr("elspeth.web.composer.service.compute_availability", _available)


def _composer(tmp_path: Path, sessions_service: SessionServiceImpl) -> ComposerServiceImpl:
    from unittest.mock import MagicMock

    from elspeth.web.catalog.protocol import CatalogService

    catalog = MagicMock(spec=CatalogService)
    catalog.list_sources.return_value = []
    catalog.list_transforms.return_value = []
    catalog.list_sinks.return_value = []
    # WebSettings requires these Composer fields before the service is built.
    settings = WebSettings(
        data_dir=tmp_path,
        composer_model="anthropic/claude-opus-4-7",
        composer_max_composition_turns=15,
        composer_context_max_prompt_tokens=200_000,
        composer_max_discovery_turns=10,
        composer_timeout_seconds=85.0,
        composer_rate_limit_per_minute=10,
        shareable_link_signing_key=b"\x00" * 32,
    )
    return ComposerServiceImpl.for_trained_operator(
        catalog=catalog,
        settings=settings,
        sessions_service=sessions_service,
        session_engine=sessions_service._engine,
    )


def _build_execution_service(
    tmp_path: Path, sessions_service: SessionServiceImpl, secret_resolver: ScopedSecretResolver, execution_fixture: ExecutionTestCustody
) -> ExecutionServiceImpl:
    """Real ExecutionServiceImpl over the REAL SessionServiceImpl so execute()'s
    get_current_state(session_id) (~execution/service.py:484) loads the persisted
    state and the interpretation gate (:515-529) sees it.

    The interpretation gate fires BEFORE validate_pipeline / generate_yaml /
    create_run and is fully REAL in BOTH branches — it raises in BLOCK and passes
    in PERMIT. Settings and yaml_generator are REAL here (unlike the earlier
    minimal fixture): a REAL WebSettings (validate_pipeline reads data_dir and
    resolves the audit DB via get_landscape_url) and the REAL yaml_generator, so
    the PERMIT path runs the REAL validate_pipeline (NO patch) against the
    complete LLM pipeline and accepts it. Only _run_pipeline is stubbed by the
    test, to avoid a live engine run; create_run still runs for real, so
    execute() returns a real run_id. The service is bound to pytest's running
    loop so its transferred execution lease can settle through the real
    completion callback; `_run_pipeline` is stubbed, so the background bridge
    is never otherwise exercised.

    WebSettings mirrors the sibling `_composer` helper (the uniform-byte
    placeholder signing key is accepted under pytest, where WebSettings allows
    insecure test keys) plus the one field the ExecutionService path needs beyond
    it: landscape_url for create_run's audit DB.
    """
    loop = asyncio.get_running_loop()
    broadcaster = ProgressBroadcaster(loop)
    settings = WebSettings(
        data_dir=tmp_path,
        composer_model="anthropic/claude-opus-4-7",
        composer_max_composition_turns=15,
        composer_context_max_prompt_tokens=200_000,
        composer_max_discovery_turns=10,
        composer_timeout_seconds=85.0,
        composer_rate_limit_per_minute=10,
        shareable_link_signing_key=b"\x00" * 32,
        landscape_url=f"sqlite:///{tmp_path}/audit.db",
        secret_wiring_allowlist=(
            SecretWiringRuleSettings(secret="RUN_BACKSTOP_PROVIDER_KEY", component_type="transform", plugin="llm", option_key="api_key"),
        ),
    )
    svc = execution_fixture.bind(
        ExecutionServiceImpl.for_trained_operator(
            loop=loop,
            broadcaster=broadcaster,
            settings=settings,
            session_service=sessions_service,
            yaml_generator=real_yaml_generator,
            secret_service=secret_resolver,
            telemetry=build_sessions_telemetry(),
            execution_lease_release_registry=execution_fixture.registry(execution_fixture.loop),
        )
    )
    return svc


PROMPT = "Rate {{ row.text }} and return JSON."
MODEL = "anthropic/claude-sonnet-4.6"


def _llm_node() -> NodeSpec:
    # A COMPLETE LLM node: provider + model + api_key + a non-empty
    # prompt_template + required_input_fields + observed schema, carrying TWO
    # pending requirements — an llm_prompt_template AND an llm_model_choice.
    # interpretation_sites then yields TWO pending sites, so execute()'s gate
    # raises (BLOCK). Resolving BOTH reviews marks both requirements
    # status="resolved", clearing every site, so the state has zero sites and the
    # REAL validate_pipeline accepts the complete pipeline -> execute() reaches
    # create_run (PERMIT). The completeness is what matters: an incomplete llm
    # node (e.g. no provider/model) fails the real validate_pipeline graph build,
    # which is why the earlier minimal fixture had to patch validate_pipeline; a
    # complete node does not.
    return NodeSpec(
        id="rate_node",
        node_type="transform",
        plugin="llm",
        input="rows",
        on_success="main",
        on_error="discard",
        options={
            "provider": "openrouter",
            "model": MODEL,
            "api_key": {"secret_ref": "RUN_BACKSTOP_PROVIDER_KEY"},
            "prompt_template": PROMPT,
            "required_input_fields": ["text"],
            "schema": {"mode": "observed"},
            INTERPRETATION_REQUIREMENTS_KEY: [
                {
                    "id": "pt",
                    "kind": InterpretationKind.LLM_PROMPT_TEMPLATE.value,
                    "user_term": "llm_prompt_template:rate_node",
                    "status": "pending",
                    "draft": PROMPT,
                    "event_id": None,
                    "accepted_value": None,
                    "accepted_artifact_hash": None,
                    "resolved_prompt_template_hash": None,
                },
                {
                    "id": "mc",
                    "kind": InterpretationKind.LLM_MODEL_CHOICE.value,
                    "user_term": "llm_model_choice:rate_node",
                    "status": "pending",
                    "draft": MODEL,
                    "event_id": None,
                    "accepted_value": None,
                    "accepted_artifact_hash": None,
                    "resolved_prompt_template_hash": None,
                },
            ],
        },
        condition=None,
        routes=None,
        fork_to=None,
        branches=None,
        policy=None,
        merge=None,
    )


async def _persist_state_with_unresolved_node(
    sessions_service: SessionServiceImpl,
    composer: ComposerServiceImpl,
    tmp_path: Path,
) -> tuple[UUID, UUID, UUID, UUID, CompositionState]:
    """Seed a session + a COMPLETE LLM pipeline (text source + llm node + json
    sink + edge) AND the two matching pending, resolvable events
    (llm_prompt_template + llm_model_choice). The complete shape is what lets the
    REAL validate_pipeline pass once both reviews resolve. Returns
    (session_id, state_id, pt_event_id, mc_event_id, state)."""
    session = await sessions_service.create_session(
        user_id="alice",
        title="run-backstop test",
        auth_provider_type="local",
    )
    session_id = session.id
    src = tmp_path / "blobs" / str(session_id) / "input.txt"
    src.parent.mkdir(parents=True, exist_ok=True)
    src.write_text("hello world\n", encoding="utf-8")
    out = tmp_path / "outputs" / str(session_id) / "out.jsonl"
    out.parent.mkdir(parents=True, exist_ok=True)
    state = CompositionState(
        source=None,
        nodes=(),
        edges=(),
        outputs=(),
        metadata=PipelineMetadata(),
        version=1,
    )
    state = state.with_source(
        SourceSpec(
            plugin="text",
            on_success="rows",
            options={"path": str(src), "column": "text", "schema": {"mode": "observed"}},
            on_validation_failure="discard",
        )
    )
    state = state.with_node(_llm_node())
    state = state.with_output(
        OutputSpec(
            name="main",
            plugin="json",
            options={
                "path": str(out),
                "schema": {"mode": "observed"},
                "mode": "write",
                "collision_policy": "auto_increment",
            },
            on_write_failure="discard",
        )
    )
    state = state.with_edge(EdgeSpec(id="e1", from_node="source", to_node="rate_node", edge_type="on_success", label=None))
    state_dict = state.to_dict()
    record = await _save_composition_state_with_compose_authority(
        sessions_service,
        session_id,
        CompositionStateData(
            nodes=state_dict["nodes"],
            sources=state_dict["sources"],
            edges=state_dict["edges"],
            outputs=state_dict["outputs"],
            metadata_=state_dict["metadata"],
            is_valid=True,
        ),
        provenance="tool_call",
    )
    # Create BOTH resolvable pending events through the writer boundary. The PT
    # event goes through the requirement-checked branch (it requires
    # options.prompt_template == llm_draft AND exactly one pending PT requirement
    # matching user_term — both staged on the node); the model_choice event falls
    # through the writer's else-branch (sessions/service.py:2936), which only
    # confirms an llm transform node with a non-empty prompt_template and does no
    # staged-requirement-shape check. Resolving BOTH marks both requirements
    # resolved, clearing every site (PERMIT).
    pt_event = (
        await sessions_service.create_pending_interpretation_event(
            session_id=session_id,
            composition_state_id=record.id,
            affected_node_id="rate_node",
            tool_call_id=f"backend_auto_surface:{uuid4()}",
            user_term="llm_prompt_template:rate_node",
            kind=InterpretationKind.LLM_PROMPT_TEMPLATE,
            llm_draft=PROMPT,
            model_identifier=composer._model,
            model_version=composer._model,
            provider="anthropic",
            composer_skill_hash=composer._composer_skill_hash,
        )
    ).event
    mc_event = (
        await sessions_service.create_pending_interpretation_event(
            session_id=session_id,
            composition_state_id=record.id,
            affected_node_id="rate_node",
            tool_call_id=f"backend_auto_surface:{uuid4()}",
            user_term="llm_model_choice:rate_node",
            kind=InterpretationKind.LLM_MODEL_CHOICE,
            llm_draft=MODEL,
            model_identifier=composer._model,
            model_version=composer._model,
            provider="anthropic",
            composer_skill_hash=composer._composer_skill_hash,
        )
    ).event
    # InterpretationEventRecord.id is a UUID (contracts/composer_interpretation.py:210).
    return session_id, record.id, pt_event.id, mc_event.id, state


@pytest.mark.asyncio
async def test_unresolved_card_blocks_run_resolving_permits(
    tmp_path: Path, sessions_service: SessionServiceImpl, secret_resolver: ScopedSecretResolver, execution_fixture: ExecutionTestCustody
) -> None:
    composer = _composer(tmp_path, sessions_service)
    execution_service = _build_execution_service(tmp_path, sessions_service, secret_resolver, execution_fixture=execution_fixture)
    session_id, _state_id, pt_event_id, mc_event_id, _state = await _persist_state_with_unresolved_node(
        sessions_service, composer, tmp_path
    )

    try:
        # 2. run-time gate BLOCKS: execute() raises on the unresolved placeholder.
        blocked_lease = await SessionOperationLease.acquire(
            sessions_service.session_operation_authority,
            session_id=session_id,
            operation_kind=SessionOperationKind.EXECUTE,
            owner_instance_id=sessions_service.session_operation_owner_instance_id,
            lease_seconds=sessions_service.session_operation_lease_seconds,
            execution_obligation=execution_service.execution_lease_release_registry.admit(
                sessions_service.session_operation_authority,
                session_id=session_id,
                owner_instance_id=sessions_service.session_operation_owner_instance_id,
                lease_seconds=sessions_service.session_operation_lease_seconds,
            ),
        )
        async with blocked_lease:
            with pytest.raises(UnresolvedInterpretationPlaceholderError):
                await execution_service.execute(
                    session_id=session_id,
                    session_operation_lease=blocked_lease,
                    user_id="alice",
                    auth_provider_type="local",
                )

        # 3. resolve BOTH pending cards as accepted-as-drafted (the prompt_template
        # and the model_choice). Resolving only one leaves a pending site and the
        # gate keeps raising; both must clear for the state to reach PERMIT.
        for event_id, kind in (
            (pt_event_id, InterpretationKind.LLM_PROMPT_TEMPLATE),
            (mc_event_id, InterpretationKind.LLM_MODEL_CHOICE),
        ):
            await sessions_service.resolve_interpretation_event(
                session_id=session_id,
                event_id=event_id,
                choice=InterpretationChoice.ACCEPTED_AS_DRAFTED,
                amended_value=None,
                actor="user:alice",
                **await reviewed_anchor_kwargs(sessions_service, session_id, event_id, kind),
            )

        # 4. with BOTH reviews resolved, the interpretation gate PERMITS. The gate
        # (execution/service.py:515-529) runs FIRST and is fully REAL here — it now
        # sees zero sites. The REAL validate_pipeline then runs (NO patch) against the
        # complete LLM pipeline (text source + llm node + json sink + edge) and
        # accepts it; only _run_pipeline is stubbed, to avoid a live engine run.
        # create_run still runs for real, so execute() returns a real run_id.
        # The secret reference retains the real destination policy and
        # out-of-band approval gate before durable envelope capture.
        approval_lease = await SessionOperationLease.acquire(
            sessions_service.session_operation_authority,
            session_id=session_id,
            operation_kind=SessionOperationKind.EXECUTE,
            owner_instance_id=sessions_service.session_operation_owner_instance_id,
            lease_seconds=sessions_service.session_operation_lease_seconds,
            execution_obligation=execution_service.execution_lease_release_registry.admit(
                sessions_service.session_operation_authority,
                session_id=session_id,
                owner_instance_id=sessions_service.session_operation_owner_instance_id,
                lease_seconds=sessions_service.session_operation_lease_seconds,
            ),
        )
        async with approval_lease:
            with pytest.raises(ExecutionSecretApprovalRequired) as approval:
                await execution_service.execute(
                    session_id=session_id,
                    session_operation_lease=approval_lease,
                    user_id="alice",
                    auth_provider_type="local",
                )

        execute_lease = await SessionOperationLease.acquire(
            sessions_service.session_operation_authority,
            session_id=session_id,
            operation_kind=SessionOperationKind.EXECUTE,
            owner_instance_id=sessions_service.session_operation_owner_instance_id,
            lease_seconds=sessions_service.session_operation_lease_seconds,
            execution_obligation=execution_service.execution_lease_release_registry.admit(
                sessions_service.session_operation_authority,
                session_id=session_id,
                owner_instance_id=sessions_service.session_operation_owner_instance_id,
                lease_seconds=sessions_service.session_operation_lease_seconds,
            ),
        )
        transferred = False
        try:
            with patch.object(execution_service, "_run_pipeline"):
                run_id = await execution_service.execute(
                    session_id=session_id,
                    session_operation_lease=execute_lease,
                    user_id="alice",
                    auth_provider_type="local",
                    secret_ack_token=approval.value.guard.ack_token,
                )
            transferred = True
        finally:
            if not transferred:
                await execute_lease.close()
        assert run_id is not None
        execution_input = await sessions_service.get_run_execution_input(run_id)
    finally:
        await execution_fixture.shutdown_service(execution_service)

    assert execution_input is not None
    resolved = secret_resolver.resolve("alice", "RUN_BACKSTOP_PROVIDER_KEY")
    assert resolved is not None
    envelope = json.loads(execution_input.envelope_json)
    assert envelope["secret_versions"] == [
        {
            "name": "RUN_BACKSTOP_PROVIDER_KEY",
            "requested_scope": None,
            "scope": "server",
            "fingerprint": resolved.fingerprint,
        }
    ]
    assert resolved.value not in execution_input.envelope_json
