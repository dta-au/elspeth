"""Real-loop coverage for explicit-approval ``set_pipeline`` prevalidation."""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from copy import deepcopy
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from hashlib import sha256
from itertools import chain, repeat
from pathlib import Path
from typing import Any, BinaryIO
from unittest.mock import AsyncMock, patch
from uuid import UUID, uuid4

import litellm
import pytest
import structlog
from httpx import ASGITransport, AsyncClient
from sqlalchemy import Engine, func, insert, inspect, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.pool import StaticPool

from elspeth.contracts.blobs import BlobRecord, InlineCustodyRequest
from elspeth.contracts.composer_audit import ComposerToolStatus
from elspeth.contracts.composer_effect_receipts import ProposalAcceptance, UserRequest
from elspeth.contracts.composer_interpretation import InterpretationKind
from elspeth.contracts.composer_llm_audit import ToolContractDialect
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.freeze import deep_thaw
from elspeth.contracts.prompt_guard import DetachedPromptGuardEvidence
from elspeth.contracts.secrets import ResolvedSecret, SecretInventoryItem, WebSecretResolver
from elspeth.contracts.session_operation import SessionOperationContext, SessionOperationKind
from elspeth.core.canonical import canonical_json, stable_hash
from elspeth.web.audit_readiness.models import ComposerEffectReadiness
from elspeth.web.audit_readiness.service import ReadinessService
from elspeth.web.blobs.protocol import BlobPendingProposalError
from elspeth.web.blobs.service import BlobServiceImpl
from elspeth.web.catalog.policy_view import PolicyCatalogView
from elspeth.web.catalog.protocol import CatalogService
from elspeth.web.composer import pipeline_custody, tool_batch
from elspeth.web.composer._compose_loop_carriers import _AdmittedLLMCompletion
from elspeth.web.composer.advisor_checkpoint import AdvisorCheckpointOwner, AdvisorCheckpointVerdict
from elspeth.web.composer.anti_anchor import AntiAnchorTracker
from elspeth.web.composer.audit import BufferingRecorder, ComposerToolFailure
from elspeth.web.composer.authority_hashing import composer_authority_hash
from elspeth.web.composer.call_arguments import CustodySafeArguments
from elspeth.web.composer.diagnostic_evidence import (
    ComposerDiagnosticEvidence,
    build_private_tool_evidence,
    diagnostic_evidence_identity,
    is_diagnostic_evidence_envelope,
)
from elspeth.web.composer.protocol import ComposerConvergenceError, ComposerPluginCrashError, ToolCallCapEvidence
from elspeth.web.composer.provider_gateway import _admit_composer_llm_completion
from elspeth.web.composer.provider_quota import ProviderInvocationOwner
from elspeth.web.composer.received_arguments import ReceivedToolArguments
from elspeth.web.composer.service import ComposerAvailability, ComposerServiceImpl
from elspeth.web.composer.state import (
    CompositionState,
    PipelineMetadata,
    SourceSpec,
    ValidationEntry,
    ValidationSummary,
)
from elspeth.web.composer.tools import ToolResult
from elspeth.web.composer.tools._common import ToolContext
from elspeth.web.composer.tools._registry import _REGISTERED_TOOLS, resolve_tool_effects
from elspeth.web.composer.tools.declarations import EffectDomain, ToolKind
from elspeth.web.composer.tools.sessions import _build_set_pipeline_candidate as real_build_admitted_set_pipeline_candidate
from elspeth.web.composer.tools.sessions import build_set_pipeline_candidate as real_build_set_pipeline_candidate
from elspeth.web.composer.tools.wire_projection import encode_semantic_arguments
from elspeth.web.composer.turn_effects import TurnEvidence
from elspeth.web.coordination.composer_operation_authority import ComposerAsyncOperationAuthority
from elspeth.web.coordination.contracts import FenceLossReason, SessionOperationFenceLost
from elspeth.web.coordination.lifecycle import SessionOperationLease
from elspeth.web.dependencies import create_catalog_service
from elspeth.web.interpretation_state import INTERPRETATION_REQUIREMENTS_KEY
from elspeth.web.plugin_policy.models import PluginAvailabilitySnapshot
from elspeth.web.plugin_policy.validation import ProfileAwareValidationResult
from elspeth.web.required_work import (
    RequiredAuthorityKind,
    RequiredWorkAuthority,
    RequiredWorkBinding,
    RequiredWorkCoordinator,
    RequiredWorkRole,
)
from elspeth.web.secrets.wiring_policy import SecretWiringRuleSettings
from elspeth.web.sessions._persist_payload import AuditMessageDraft
from elspeth.web.sessions.composer_operations import ComposerOperationError
from elspeth.web.sessions.engine import create_session_engine
from elspeth.web.sessions.models import (
    blob_deletion_cleanups_table,
    blobs_table,
    chat_messages_table,
    composer_async_operations_table,
    composer_tool_effect_receipts_table,
    composition_proposals_table,
    composition_states_table,
    proposal_events_table,
    quota_provider_attempts_table,
    session_operation_fences_table,
    sessions_table,
)
from elspeth.web.sessions.proposal_blob_refs import ProposalResourceUnavailableError
from elspeth.web.sessions.protocol import CompositionStateData
from elspeth.web.sessions.schema import initialize_session_schema
from elspeth.web.sessions.schemas import RecomposeRequest
from elspeth.web.sessions.service import SessionServiceImpl
from elspeth.web.sessions.telemetry import build_sessions_telemetry
from tests.fixtures.identities import ensure_test_identity, grant_test_pipeline_user
from tests.fixtures.resource_identity import UUID_SPELLINGS, uuid_spelling
from tests.helpers.call_arguments import stand_in_custody_safe
from tests.helpers.composer_effect_origins import effect_binder
from tests.helpers.composer_effect_receipts import (
    EFFECT_RECEIPTS,
    EffectOutcome,
    EffectResource,
    admitted_provider_attempt,
    assert_effect_receipts,
    fault_chat_insert,
    read_tool_audit,
)
from tests.helpers.session_fences import ensure_session_fence, fenced_operation_context, seed_session_operation_fence
from tests.helpers.stage_entry import require_stage_entry
from tests.helpers.tool_calls import execute_tool as real_execute_tool
from tests.helpers.web_sources import graph_source
from tests.unit.web.audit_readiness.test_service import _OK, _ExecutionServiceDouble
from tests.unit.web.composer.conftest import (
    _fake_llm_response as _raw_fake_llm_response,
)
from tests.unit.web.composer.conftest import (
    _FakeLLMResponse,
    _make_settings,
)
from tests.unit.web.coordination.test_composer_operation_authority import admit
from tests.unit.web.sessions.session_test_authority import FencedSessionServiceHarness
from tests.unit.web.sessions.test_freeform_route_custody import _file_app
from tests.unit.web.sessions.test_run_composer_turn import _run, _running_job

_PROPOSAL_SESSION_ID = "00000000-0000-4000-8000-000000000001"


@dataclass(frozen=True, slots=True)
class _Harness:
    engine: Engine
    sessions: SessionServiceImpl
    service: ComposerServiceImpl
    catalog: CatalogService
    session_id: str
    user_message_id: str


class _ScriptedLLM:
    """Replay admitted completions for callers that patch the gateway."""

    def __init__(self, *responses: _AdmittedLLMCompletion) -> None:
        self._responses = list(responses)
        self.message_snapshots: list[list[dict[str, Any]]] = []

    async def __call__(
        self,
        messages: list[dict[str, Any]],
        _tools: Any,
        *,
        provider_custody: object | None = None,
        prompt_guard_evidence: DetachedPromptGuardEvidence,
    ) -> _AdmittedLLMCompletion:
        self.message_snapshots.append(deepcopy(prompt_guard_evidence.for_transport(messages)))
        if not self._responses:
            return _fake_llm_response(content="Done.")
        return self._responses.pop(0)


def _fake_llm_response(*, content: str | None = None, tool_calls: tuple[dict[str, Any], ...] = ()) -> _AdmittedLLMCompletion:
    return _admit_composer_llm_completion(_raw_fake_llm_response(content=content, tool_calls=tool_calls))


class _ScriptedProvider:
    """Replay raw completions and read the requests received by LiteLLM."""

    def __init__(self, *responses: _FakeLLMResponse) -> None:
        self.complete = AsyncMock(
            spec=litellm.acompletion,
            side_effect=chain(responses, repeat(_raw_fake_llm_response(content="Done."))),
        )

    @property
    def message_snapshots(self) -> list[list[dict[str, Any]]]:
        return [call.kwargs["messages"] for call in self.complete.call_args_list]


async def _clean_advisor_checkpoint(*_args: object, **_kwargs: object) -> AdvisorCheckpointVerdict:
    """Keep proposal-prevalidation tests independent of the real advisor."""
    if _kwargs["phase"] == "end":
        from elspeth.web.composer.turn_effects import AdvisorPublicationReview

        review = _kwargs["publication_review"]
        assert type(review) is AdvisorPublicationReview
        return AdvisorCheckpointVerdict(
            ok=True, blocking=False, findings_text="CLEAN", publication_verdict="ADMIT", publication_binding=review.binding
        )
    return AdvisorCheckpointVerdict(ok=True, blocking=False, findings_text="CLEAN")


class _FinalRejectingCatalog(PolicyCatalogView):
    """Request catalog that rejects one otherwise-valid complete candidate."""

    def validate_composition_state(self, state: CompositionState) -> ProfileAwareValidationResult:
        raw = state.validate()
        if raw.is_valid and state.metadata.name == "final-profile-reject":
            raw = ValidationSummary(
                is_valid=False,
                errors=(
                    ValidationEntry(
                        component="policy:final",
                        message="The request-scoped profile rejects this complete composition.",
                        severity="high",
                        error_code="profile_complete_state_rejected",
                    ),
                ),
                warnings=raw.warnings,
                suggestions=raw.suggestions,
                edge_contracts=raw.edge_contracts,
                semantic_contracts=raw.semantic_contracts,
            )
        return ProfileAwareValidationResult(
            authored_state=state,
            executable_state=state,
            policy_findings=(),
            validation=raw,
        )


class _PreproposalBaseSignal(BaseException):
    """Test-only shutdown-style signal outside the ``Exception`` hierarchy."""


def _incremental_base_state(tmp_path: Path, session_id: str = _PROPOSAL_SESSION_ID) -> CompositionState:
    """Non-empty base keeps these legacy incremental-prevalidation tests scoped."""
    return CompositionState(
        source=SourceSpec(
            plugin="csv",
            on_success="existing_rows",
            options={
                "path": str(tmp_path / "blobs" / session_id / "existing.csv"),
                "schema": {"mode": "observed"},
            },
            on_validation_failure="discard",
        ),
        nodes=(),
        edges=(),
        outputs=(),
        metadata=PipelineMetadata(),
        version=1,
    )


def _harness(
    tmp_path: Path,
    *,
    engine: Engine | None = None,
    secret_service: WebSecretResolver | None = None,
    secret_rules: tuple[SecretWiringRuleSettings, ...] = (),
) -> _Harness:
    if engine is None:
        engine = create_session_engine(
            "sqlite:///:memory:",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
    initialize_session_schema(engine)
    with engine.begin() as conn:
        ensure_test_identity(conn, identity_id="proposal-prevalidation-user")
        grant_test_pipeline_user(conn, identity_id="proposal-prevalidation-user")
    blobs = BlobServiceImpl(engine, tmp_path)
    sessions = FencedSessionServiceHarness(
        engine,
        data_dir=tmp_path,
        telemetry=build_sessions_telemetry(),
        log=structlog.get_logger("test.composer.phase3.sessions"),
        inline_blob_read=lambda context, blob_id: blobs.read_blob_content_sync(blob_id, context),
    )
    session_id = _PROPOSAL_SESSION_ID
    user_message_id = str(uuid4())
    now = datetime.now(UTC)
    with engine.begin() as conn:
        conn.execute(
            insert(sessions_table).values(
                id=session_id,
                user_id="proposal-prevalidation-user",
                auth_provider_type="local",
                title="Proposal prevalidation",
                trust_mode="explicit_approve",
                density_default="high",
                created_at=now,
                updated_at=now,
            )
        )
        conn.execute(
            insert(chat_messages_table).values(
                id=user_message_id,
                session_id=session_id,
                role="user",
                content="Build a reviewed pipeline.",
                raw_content=None,
                tool_calls=None,
                tool_call_id=None,
                sequence_no=1,
                writer_principal="route_user_message",
                created_at=now,
                composition_state_id=None,
                parent_assistant_id=None,
            )
        )
    catalog = create_catalog_service()
    with patch(
        "elspeth.web.composer.service.compute_availability",
        return_value=ComposerAvailability(available=True, model="test-model", provider="test"),
    ):
        service = ComposerServiceImpl.for_trained_operator(
            catalog=catalog,
            settings=_make_settings(tmp_path, secret_wiring_allowlist=secret_rules),
            sessions_service=sessions,
            session_engine=engine,
            blob_service=blobs,
            secret_service=secret_service,
        )
    service._advisor_checkpoint._run_advisor_checkpoint = _clean_advisor_checkpoint  # type: ignore[method-assign]
    return _Harness(
        engine=engine,
        sessions=sessions,
        service=service,
        catalog=catalog,
        session_id=session_id,
        user_message_id=user_message_id,
    )


def _valid_pipeline_args(tmp_path: Path, *, metadata_name: str = "proposal-valid") -> dict[str, Any]:
    return {
        "source": graph_source("main"),
        "nodes": [],
        "edges": [],
        "outputs": [
            {
                "sink_name": "main",
                "plugin": "json",
                "options": {
                    "path": str(tmp_path / "outputs" / _PROPOSAL_SESSION_ID / "result.jsonl"),
                    "schema": {"mode": "observed"},
                    "format": "jsonl",
                    "mode": "write",
                    "collision_policy": "auto_increment",
                },
                "on_write_failure": "discard",
            }
        ],
        "metadata": {"name": metadata_name},
    }


def _stored_pipeline_state(arguments: dict[str, Any], *, sources: dict[str, Any], version: int) -> CompositionState:
    """Seed the current writer shape independently of set_pipeline admission."""
    outputs = []
    for output in arguments["outputs"]:
        stored_output = dict(output)
        stored_output["name"] = stored_output.pop("sink_name")
        outputs.append(stored_output)
    payload = {
        "version": version,
        "sources": sources,
        "nodes": arguments["nodes"],
        "edges": arguments["edges"],
        "outputs": outputs,
        "metadata": {"description": "", **arguments["metadata"]},
    }
    state = CompositionState.from_dict(payload)
    assert state.to_dict() == payload
    return state


def _tool_turn(call_id: str, tool_name: str, arguments: dict[str, Any]) -> _AdmittedLLMCompletion:
    return _admit_composer_llm_completion(_raw_tool_turn(call_id, tool_name, arguments))


def _raw_tool_turn(call_id: str, tool_name: str, arguments: dict[str, Any]) -> _FakeLLMResponse:
    return _raw_fake_llm_response(
        tool_calls=(
            {
                "id": call_id,
                "name": tool_name,
                "arguments": arguments,
            },
        )
    )


def _inline_pipeline_args(tmp_path: Path) -> dict[str, Any]:
    args = _valid_pipeline_args(tmp_path, metadata_name="inline-proposal")
    args["source"] = {
        "plugin": "csv",
        "on_success": "main",
        "options": {"schema": {"mode": "observed"}},
        "on_validation_failure": "discard",
        "inline_blob": {
            "filename": "candidate.csv",
            "mime_type": "text/csv",
            "content": "value\n42\n",
            "description": "Prepared only for a pending proposal",
        },
    }
    return args


def _inline_prompt_pipeline_args(tmp_path: Path, prompt: str) -> dict[str, Any]:
    args = _valid_pipeline_args(tmp_path, metadata_name="inline-prompt")
    args["source"]["on_success"] = "rows"
    args["source"]["options"]["schema"] = {"mode": "fixed", "fields": ["value: str"]}
    args["nodes"] = [
        {
            "id": "summarize",
            "node_type": "transform",
            "plugin": "llm",
            "input": "rows",
            "on_success": "main",
            "on_error": "discard",
            "options": {
                "provider": "bedrock",
                "model": "bedrock/anthropic.claude-3-haiku-20240307-v1:0",
                "system_prompt": "Return a concise summary.",
                "prompt_template": {"inline_blob": {"filename": "prompt.txt", "mime_type": "text/plain", "content": prompt}},
                "required_input_fields": ["value"],
                "schema": {"mode": "observed"},
            },
        }
    ]
    return args


@pytest.mark.parametrize("kind", [SessionOperationKind.PROPOSAL, SessionOperationKind.COMPOSE])
def test_proposal_replay_refuses_fresh_prompt_without_writing_blob(tmp_path: Path, kind: SessionOperationKind) -> None:
    """Stored proposals must already own their prompt files."""
    harness = _harness(tmp_path)
    prompt = "Summarize {{ row.value }}."
    args = _inline_prompt_pipeline_args(tmp_path, prompt)
    assert "inline_blob" not in args["source"]
    state = _incremental_base_state(tmp_path)
    snapshot = PluginAvailabilitySnapshot.for_trained_operator(harness.catalog)
    catalog = PolicyCatalogView.for_trained_operator(harness.catalog, snapshot)
    root = tmp_path / "blobs"
    before = {path: path.read_bytes() for path in root.rglob("*") if path.is_file()}
    replay = kind is SessionOperationKind.PROPOSAL
    message = (
        "Stored pipeline proposal contains inline file content" if replay else "Composer blob mutation requires an exact effect origin"
    )
    with (
        fenced_operation_context(harness.engine, harness.session_id, operation_kind=kind) as context,
        pytest.raises(AuditIntegrityError, match=message),
    ):
        real_execute_tool(
            "set_pipeline",
            args,
            state,
            catalog,
            plugin_snapshot=snapshot,
            session_engine=harness.engine,
            session_id=harness.session_id,
            data_dir=str(tmp_path),
            session_operation_context=context,
            session_operation_authority=harness.sessions.session_operation_authority,
            user_message_id=harness.user_message_id,
            user_message_content=prompt,
            effect_origin=ProposalAcceptance(uuid4()) if replay else None,
            composer_model_identifier="model",
            composer_model_version="version",
            composer_provider="test",
            composer_skill_hash="a" * 64,
            tool_arguments_hash="b" * 64,
        )
    assert _count_rows(harness.engine, blobs_table) == 0
    assert {path: path.read_bytes() for path in root.rglob("*") if path.is_file()} == before


def _count_rows(engine: Engine, table: Any) -> int:
    with engine.connect() as conn:
        return int(conn.execute(select(func.count()).select_from(table)).scalar_one())


def _persisted_tool_content(harness: _Harness, tool_call_id: str) -> str:
    with harness.engine.connect() as conn:
        return str(
            conn.execute(
                select(chat_messages_table.c.content)
                .where(chat_messages_table.c.session_id == harness.session_id)
                .where(chat_messages_table.c.role == "tool")
                .where(chat_messages_table.c.tool_call_id == tool_call_id)
            ).scalar_one()
        )


def _multi_file_pipeline_args(tmp_path: Path) -> tuple[dict[str, Any], dict[str, bytes]]:
    template = "Summarize {{ row.value }}."
    system = "Return only a concise summary."
    args = _inline_prompt_pipeline_args(tmp_path, template)
    args["source"] = _inline_pipeline_args(tmp_path)["source"]
    args["source"]["on_success"] = "rows"
    args["source"]["options"]["schema"] = {"mode": "fixed", "fields": ["value: str"]}
    args["nodes"][0]["options"]["system_prompt"] = {
        "inline_blob": {"filename": "system.txt", "mime_type": "text/plain", "content": system},
    }
    return args, {"candidate.csv": b"value\n42\n", "prompt.txt": template.encode(), "system.txt": system.encode()}


def _effect_resources(harness: _Harness, files: dict[str, bytes]) -> tuple[EffectResource, ...]:
    with harness.engine.connect() as connection:
        blobs = connection.execute(select(blobs_table).where(blobs_table.c.session_id == harness.session_id)).all()
    assert sorted(blob.filename for blob in blobs) == sorted(files)
    resources = []
    for blob in blobs:
        content = files[blob.filename]
        assert blob.status == "ready"
        assert Path(blob.storage_path).read_bytes() == content
        assert blob.content_hash == sha256(content).hexdigest()
        assert blob.size_bytes == len(content)
        resources.append(EffectResource(blob.id, content))
    return tuple(resources)


def test_effect_receipt_census_matches_live_blob_mutation_declarations(tmp_path: Path) -> None:
    assert {tool.name for tool in _REGISTERED_TOOLS if tool.kind is ToolKind.BLOB_MUTATION and tool.blob_store_only} == {
        "create_blob",
        "report_composer_bug",
        "update_blob",
        "delete_blob",
    }
    plain = _valid_pipeline_args(tmp_path)
    source = _inline_pipeline_args(tmp_path)
    prompt = _inline_prompt_pipeline_args(tmp_path, "Summarize {{ row.value }}.")
    assert EffectDomain.BLOB_STORE not in resolve_tool_effects("set_pipeline", ReceivedToolArguments(plain)).domains
    for case in (source, prompt):
        assert EffectDomain.BLOB_STORE in resolve_tool_effects("set_pipeline", ReceivedToolArguments(case)).domains
    assert "emit_pipeline_proposal" not in {tool.name for tool in _REGISTERED_TOOLS}


def _start_approval_job(harness: _Harness) -> SessionOperationContext:
    """Start an admitted retry of the exact persisted user message."""
    owner = harness.sessions.session_operation_owner_instance_id
    sid = UUID(harness.session_id)
    ensure_session_fence(harness.engine, sid, owner_instance_id=owner)
    authority = ComposerAsyncOperationAuthority(harness.engine, owner_instance_id=owner, claim_lease_seconds=30)
    request = RecomposeRequest(operation_id=str(uuid4()), expected_user_message_id=UUID(harness.user_message_id))
    record, fresh = admit(authority, sid, request, actor="proposal-prevalidation-user")
    assert fresh
    (claim,) = authority.claim_next(limit=1)
    context = harness.sessions.session_operation_authority.start_composer_async_operation(
        claim, owner_instance_id=owner, lease_seconds=60, auth_provider_type="local"
    )
    job = authority.get(session_id=sid, operation_id=record.operation_id)
    assert job is not None and job.status == "running" and job.user_message_id == UUID(harness.user_message_id)
    assert (job.session_operation_id, job.session_operation_epoch) == (context.fence.operation_id, context.fence.operation_epoch)
    return context


@contextmanager
def _approval_job(harness: _Harness) -> Iterator[SessionOperationContext]:
    context = _start_approval_job(harness)
    try:
        yield context
    finally:
        harness.sessions.session_operation_authority.release(context)


async def _compose_effect_receipt_case(
    harness: _Harness,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    context: SessionOperationContext,
    call_id: str,
    tool_name: str,
    arguments: dict[str, Any],
    fail_audit: bool,
    refuse_proposal: bool = False,
    expected_status: ComposerToolStatus = ComposerToolStatus.SUCCESS,
    feedback: list[str] | None = None,
) -> str:
    existing_source = tmp_path / "blobs" / harness.session_id / "existing.csv"
    existing_source.parent.mkdir(parents=True, exist_ok=True)
    existing_source.write_text("value\n1\n", encoding="utf-8")
    wire = encode_semantic_arguments(tool_name, harness.service._planner_dialect, arguments) if tool_name != "set_pipeline" else arguments
    attempts: list[str] = []

    async def completion(**_kwargs: Any) -> Any:
        if attempts:
            if feedback is not None:
                feedback.extend(m["content"] for m in _kwargs["messages"] if m["role"] == "tool" and m["tool_call_id"] == call_id)
            return _raw_fake_llm_response(content="Done.")
        attempts.append(admitted_provider_attempt(harness.engine, context))
        return _raw_fake_llm_response(tool_calls=({"id": call_id, "name": tool_name, "arguments": wire},))

    monkeypatch.setattr("litellm.acompletion", completion)
    if refuse_proposal:

        async def refuse(**_kwargs: Any) -> None:
            assert entered is not None
            entered()
            raise ProposalResourceUnavailableError("A candidate resource became unavailable")

        monkeypatch.setattr(harness.sessions, "create_pipeline_composition_proposal", refuse)
    faults = []
    if fail_audit:
        faults = fault_chat_insert(
            monkeypatch, harness.sessions, lambda fields: fields["role"] == "tool" and fields["tool_call_id"] == call_id
        )
    coordinator = RequiredWorkCoordinator(
        RequiredWorkAuthority(RequiredAuthorityKind.SYNCHRONOUS_COMPOSE, context, invocation_id=str(uuid4()))
    )
    required_work = RequiredWorkBinding(coordinator, 0, 0, RequiredWorkRole.TURN)
    with (
        require_stage_entry() if refuse_proposal else nullcontext() as entered,
        pytest.raises(AuditIntegrityError) if fail_audit else nullcontext() as raised,
    ):
        await harness.service.compose(
            "Make the requested change to the session file or pipeline.",
            [],
            _incremental_base_state(tmp_path),
            session_id=harness.session_id,
            user_id="proposal-prevalidation-user",
            user_message_id=harness.user_message_id,
            session_operation_context=context,
            required_work=required_work,
            provider_owner=ProviderInvocationOwner(service=harness.sessions, required_work=required_work),
        )
    coordinator.assert_completed()
    responses, invocations, audit_kinds = read_tool_audit(harness.engine, harness.session_id, call_id, expected_fence=context.fence)
    assert "llm_call_audit" in audit_kinds
    if fail_audit:
        assert raised is not None
        (fault,) = faults
        assert raised.value.__cause__ is fault
        assert responses == []
        assert invocations == []
    else:
        assert responses == [call_id]
        (invocation,) = invocations
        assert invocation.tool_name == tool_name
        assert invocation.status == expected_status.value
    (attempt_id,) = attempts
    return attempt_id


@pytest.mark.asyncio
@pytest.mark.parametrize("fail_audit", [True, False], ids=["p4-fault", "p4-success"])
@pytest.mark.parametrize(
    ("tool_name", "effect_kind"),
    [
        pytest.param("create_blob", "create", id="create"),
        pytest.param("report_composer_bug", "create", id="report"),
        pytest.param("update_blob", "replace", id="update"),
        pytest.param("delete_blob", "delete", id="delete"),
    ],
)
async def test_blob_effect_is_bound_to_its_tool_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tool_name: str, effect_kind: str, fail_audit: bool
) -> None:
    harness = _harness(tmp_path, engine=create_session_engine(f"sqlite:///{tmp_path / 'sessions.db'}"))
    args: dict[str, Any]
    seeded_blob = None
    if tool_name in {"update_blob", "delete_blob"}:
        await harness.sessions.update_composer_preferences(
            UUID(harness.session_id), trust_mode="auto_commit", density_default="high", actor="user:proposal-prevalidation-user"
        )
        with fenced_operation_context(harness.engine, harness.session_id, operation_kind=SessionOperationKind.CREATE) as seed_context:
            seeded_blob = await EFFECT_RECEIPTS.create_test_blob(
                BlobServiceImpl(harness.engine, tmp_path), seed_context, created_by="assistant"
            )
        args = {"blob_id": str(seeded_blob.id)}
        if tool_name == "update_blob":
            args["content"] = "Updated notes.\n"
    elif tool_name == "report_composer_bug":
        args = {
            "summary": "The file listing description differs from the display.",
            "expected_behavior": "The display shows the filename.",
            "observed_behavior": "The display shows the description.",
        }
    else:
        args = {"filename": "notes.txt", "mime_type": "text/plain", "content": "Session notes.\n"}

    call_id = f"call_{tool_name}"
    with fenced_operation_context(
        harness.engine, harness.session_id, owner_instance_id=harness.sessions.session_operation_owner_instance_id
    ) as context:
        attempt_id = await _compose_effect_receipt_case(
            harness, tmp_path, monkeypatch, context=context, call_id=call_id, tool_name=tool_name, arguments=args, fail_audit=fail_audit
        )
        with harness.engine.connect() as connection:
            blobs = connection.execute(select(blobs_table).where(blobs_table.c.session_id == harness.session_id)).all()
        if tool_name == "delete_blob":
            assert seeded_blob is not None
            assert blobs == []
            assert not Path(seeded_blob.storage_path).exists()
            resource = EffectResource(str(seeded_blob.id), b"Original notes.\n")
        else:
            (blob,) = blobs
            assert blob.status == "ready"
            content = Path(blob.storage_path).read_bytes()
            if tool_name == "report_composer_bug":
                report = json.loads(content)
                assert report["observations"] == args
                assert report["context"]["user_message_id"] == harness.user_message_id
            else:
                assert content == args["content"].encode()
                if seeded_blob is not None:
                    assert blob.id == str(seeded_blob.id)
            assert blob.content_hash == sha256(content).hexdigest()
            resource = EffectResource(blob.id, content)
    if fail_audit and tool_name == "create_blob":
        with fenced_operation_context(
            harness.engine, harness.session_id, owner_instance_id=harness.sessions.session_operation_owner_instance_id
        ) as other_context:
            assert other_context.fence.operation_id != context.fence.operation_id
            assert other_context.fence.operation_epoch != context.fence.operation_epoch
            unrelated_evidence = build_private_tool_evidence(
                session_id=harness.session_id,
                operation_id=other_context.fence.operation_id,
                operation_epoch=other_context.fence.operation_epoch,
                tool_call_id=call_id,
                tool_name=tool_name,
                status=ComposerToolStatus.SUCCESS.value,
                arguments_canonical=canonical_json(args),
                result_canonical=canonical_json({"success": True}),
            )
            await harness.sessions.add_messages_atomic(
                UUID(harness.session_id),
                (
                    AuditMessageDraft(
                        role="audit", content="Tool evidence for a different operation", tool_calls=(unrelated_evidence.to_envelope(),)
                    ),
                ),
                writer_principal="compose_loop",
                session_operation_context=other_context,
            )
        assert read_tool_audit(harness.engine, harness.session_id, call_id, expected_fence=other_context.fence)[:2] == (
            [],
            [unrelated_evidence],
        )
    await assert_effect_receipts(
        harness.sessions,
        context=context,
        user_message_id=harness.user_message_id,
        provider_attempt_id=attempt_id,
        tool_call_id=call_id,
        tool_name=tool_name,
        effect_kind=effect_kind,
        resources=(resource,),
        expected_outcome="missing_evidence" if fail_audit else "settled",
    )


def _seed_hashless_output(harness: _Harness, tmp_path: Path, *, status: str, size_bytes: int = 0) -> tuple[str, Path]:
    blob_id = str(uuid4())
    filename = "output.csv"
    storage = BlobServiceImpl(harness.engine, tmp_path)._storage_path(harness.session_id, blob_id, filename)
    with harness.engine.begin() as conn:
        conn.execute(
            insert(blobs_table).values(
                id=blob_id,
                session_id=harness.session_id,
                filename=filename,
                mime_type="text/csv",
                size_bytes=size_bytes,
                content_hash=None,
                storage_path=str(storage),
                created_at=datetime.now(UTC),
                created_by="pipeline",
                status=status,
            )
        )
    return blob_id, storage


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "file_present"),
    [
        pytest.param("error", False, id="absent-error-output"),
        pytest.param("pending", False, id="unretained-pending-output"),
        pytest.param("pending", True, id="present-empty-output"),
    ],
)
async def test_composer_deletes_hashless_output(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, status: str, file_present: bool) -> None:
    harness = _harness(tmp_path, engine=create_session_engine(f"sqlite:///{tmp_path / 'sessions.db'}"))
    await harness.sessions.update_composer_preferences(
        UUID(harness.session_id), trust_mode="auto_commit", density_default="high", actor="user:proposal-prevalidation-user"
    )
    blob_id, storage = _seed_hashless_output(harness, tmp_path, status=status)
    if file_present:
        storage.parent.mkdir(parents=True, exist_ok=True)
        storage.write_bytes(b"")

    call_id = "call_delete_hashless_output"
    with fenced_operation_context(
        harness.engine, harness.session_id, owner_instance_id=harness.sessions.session_operation_owner_instance_id
    ) as context:
        attempt_id = await _compose_effect_receipt_case(
            harness,
            tmp_path,
            monkeypatch,
            context=context,
            call_id=call_id,
            tool_name="delete_blob",
            arguments={"blob_id": blob_id},
            fail_audit=False,
        )

    assert _count_rows(harness.engine, blobs_table) == 0
    assert not storage.exists()
    (finding,) = await EFFECT_RECEIPTS.read(harness.sessions, UUID(harness.session_id))
    assert finding.outcome == "settled"
    assert finding.receipt.tool_call_id == call_id
    assert finding.receipt.provider_attempt_id == attempt_id
    assert finding.receipt.result_snapshot.to_dict() == {
        "blob_id": blob_id,
        "content_hash": sha256(b"").hexdigest() if file_present else None,
        "size_bytes": 0,
        "status": "deleted",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("size_bytes", [0, 1], ids=["zero-size", "missing-bytes"])
async def test_composer_hashless_output_delete_preserves_pending_proposal_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, size_bytes: int
) -> None:
    harness = _harness(tmp_path, engine=create_session_engine(f"sqlite:///{tmp_path / 'sessions.db'}"))
    await harness.sessions.update_composer_preferences(
        UUID(harness.session_id), trust_mode="auto_commit", density_default="high", actor="user:proposal-prevalidation-user"
    )
    blob_id, storage = _seed_hashless_output(harness, tmp_path, status="pending", size_bytes=size_bytes)
    proposal_id = str(uuid4())
    arguments = {"blob_id": blob_id}
    now = datetime.now(UTC)
    with harness.engine.begin() as conn:
        conn.execute(
            insert(composition_proposals_table).values(
                id=proposal_id,
                session_id=harness.session_id,
                tool_call_id="call_pending_output_proposal",
                tool_name="delete_blob",
                status="pending",
                summary="Review output deletion",
                rationale="Review requested",
                affects=["blob"],
                arguments_json=arguments,
                arguments_redacted_json=arguments,
                created_at=now,
                updated_at=now,
            )
        )

    call_id = "call_delete_retained_hashless_output"
    refusals: list[BlobPendingProposalError] = []
    delete = BlobServiceImpl._delete_blob_with_ledger

    def observe_delete(service: BlobServiceImpl, **kwargs: Any) -> None:
        try:
            delete(service, **kwargs)
        except BlobPendingProposalError as error:
            refusals.append(error)
            raise

    monkeypatch.setattr(BlobServiceImpl, "_delete_blob_with_ledger", observe_delete)
    with fenced_operation_context(
        harness.engine, harness.session_id, owner_instance_id=harness.sessions.session_operation_owner_instance_id
    ) as context:
        await _compose_effect_receipt_case(
            harness,
            tmp_path,
            monkeypatch,
            context=context,
            call_id=call_id,
            tool_name="delete_blob",
            arguments=arguments,
            fail_audit=False,
            expected_status=ComposerToolStatus.FAILED,
        )

    payload = json.loads(_persisted_tool_content(harness, call_id))
    assert payload["success"] is False
    (refusal,) = refusals
    assert refusal.blob_id == blob_id
    assert refusal.proposal_id == proposal_id
    assert _count_rows(harness.engine, blobs_table) == 1
    assert not storage.exists()
    assert _count_rows(harness.engine, blob_deletion_cleanups_table) == 0
    assert await EFFECT_RECEIPTS.read(harness.sessions, UUID(harness.session_id)) == ()


@pytest.mark.asyncio
async def test_unsettled_effect_receipt_is_excluded_from_readiness_while_fence_is_live(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness = _harness(tmp_path, engine=create_session_engine(f"sqlite:///{tmp_path / 'sessions.db'}"))
    call_id = "call_live_fence"
    args = {"filename": "notes.txt", "mime_type": "text/plain", "content": "Session notes.\n"}
    with fenced_operation_context(
        harness.engine, harness.session_id, owner_instance_id=harness.sessions.session_operation_owner_instance_id
    ) as context:
        attempt = await _compose_effect_receipt_case(
            harness, tmp_path, monkeypatch, context=context, call_id=call_id, tool_name="create_blob", arguments=args, fail_audit=True
        )
        await assert_effect_receipts(
            harness.sessions,
            context=context,
            user_message_id=harness.user_message_id,
            provider_attempt_id=attempt,
            tool_call_id=call_id,
            tool_name="create_blob",
            effect_kind="create",
            resources=_effect_resources(harness, {"notes.txt": b"Session notes.\n"}),
            expected_outcome="missing_evidence",
            live_fence=True,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("trust_mode", "fail_audit", "refuse_proposal", "prompt_quota_failure", "expected_outcome"),
    [
        pytest.param("auto_commit", True, False, False, "missing_evidence", id="direct-p4-fault"),
        pytest.param("auto_commit", False, False, False, "settled", id="direct-p4-success"),
        pytest.param("auto_commit", False, False, True, "settled", id="direct-prompt-quota"),
        pytest.param("explicit_approve", False, False, True, "settled", id="approval-prompt-quota"),
        pytest.param("explicit_approve", True, True, False, "missing_evidence", id="approval-no-proposal-p4-fault"),
        pytest.param("explicit_approve", True, False, False, "proposal_backed", id="approval-proposal-p4-fault"),
        pytest.param("explicit_approve", False, False, False, "proposal_backed", id="approval-p4-success"),
    ],
)
async def test_set_pipeline_custody_is_bound_to_its_tool_call(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    trust_mode: str,
    fail_audit: bool,
    refuse_proposal: bool,
    prompt_quota_failure: bool,
    expected_outcome: EffectOutcome,
) -> None:
    harness = _harness(tmp_path, engine=create_session_engine(f"sqlite:///{tmp_path / 'sessions.db'}"))
    if trust_mode == "auto_commit":
        await harness.sessions.update_composer_preferences(
            UUID(harness.session_id), trust_mode="auto_commit", density_default="high", actor="user:proposal-prevalidation-user"
        )
    args, files = _multi_file_pipeline_args(tmp_path)
    feedback: list[str] = []
    needed = sum(map(len, files.values()))
    limit = len(files["candidate.csv"])
    if prompt_quota_failure:
        harness.service._settings = harness.service._settings.model_copy(update={"max_blob_storage_per_session_bytes": limit})
        # The call must leave neither files nor effect receipts, even if the source alone would fit.
        files = {}
    call_id = "call_set_pipeline_custody"
    proposal_exists = trust_mode == "explicit_approve" and not refuse_proposal and not prompt_quota_failure
    with (
        _approval_job(harness)
        if proposal_exists
        else fenced_operation_context(
            harness.engine, harness.session_id, owner_instance_id=harness.sessions.session_operation_owner_instance_id
        ) as context
    ):
        attempt_id = await _compose_effect_receipt_case(
            harness,
            tmp_path,
            monkeypatch,
            context=context,
            call_id=call_id,
            tool_name="set_pipeline",
            arguments=args,
            fail_audit=fail_audit,
            refuse_proposal=refuse_proposal,
            expected_status=ComposerToolStatus.FAILED if prompt_quota_failure else ComposerToolStatus.SUCCESS,
            feedback=feedback if prompt_quota_failure else None,
        )
    resources = _effect_resources(harness, files)
    with harness.engine.connect() as connection:
        proposal_calls = (
            connection.execute(
                select(composition_proposals_table.c.tool_call_id).where(composition_proposals_table.c.session_id == harness.session_id)
            )
            .scalars()
            .all()
        )
        checkpoints = connection.execute(
            select(composition_states_table.c.id).where(composition_states_table.c.session_id == harness.session_id)
        ).all()
    assert proposal_calls == ([call_id] if proposal_exists else [])
    assert bool(checkpoints) is (not fail_audit and trust_mode == "auto_commit" and not prompt_quota_failure)
    if checkpoints:
        pending = await harness.sessions.list_interpretation_events(UUID(harness.session_id), status="pending")
        assert [card.affected_node_id for card in pending if card.kind is InterpretationKind.LLM_PROMPT_TEMPLATE] == ["summarize"]
    if prompt_quota_failure:
        persisted = json.loads(_persisted_tool_content(harness, call_id))
        assert persisted["validation"]["errors"][0]["error_code"] == "blob_quota_exceeded"
        assert feedback
        assert all(
            part in feedback[0]
            for part in ("Storage quota exceeded. 0 bytes used", f"{needed} bytes needed", f"limit {limit} bytes", "Shorten")
        ), feedback
    await assert_effect_receipts(
        harness.sessions,
        context=context,
        user_message_id=harness.user_message_id,
        provider_attempt_id=attempt_id,
        tool_call_id=call_id,
        tool_name="set_pipeline",
        effect_kind="approval_custody" if trust_mode == "explicit_approve" else "custody",
        resources=resources,
        expected_outcome=expected_outcome,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["prompt_template", "system_prompt"])
@pytest.mark.parametrize(
    ("fault", "turn"),
    [
        ("deleted", "plain"),
        ("deleted", "edit"),
        ("deleted", "advisor"),
        ("pending", "plain"),
        ("hash", "edit"),
        ("malformed", "plain"),
        ("binary", "advisor"),
        ("utf8", "plain"),
        ("oversized", "plain"),
        ("damaged_row", "plain"),
    ],
)
async def test_unavailable_prompt_file_keeps_the_finding_and_other_cards(tmp_path: Path, field: str, fault: str, turn: str) -> None:
    """An unreadable file blocks execution but must not interrupt publication of independent reviews."""
    from elspeth.core.blobs_inline import BLOB_INLINE_PER_REF_BYTE_CAP
    from elspeth.web.composer.tools._common import _options_with_default_llm_reviews

    harness = _harness(tmp_path, engine=create_session_engine(f"sqlite:///{tmp_path / 'sessions.db'}"))
    session_id = UUID(harness.session_id)
    await harness.sessions.update_composer_preferences(
        session_id, trust_mode="auto_commit", density_default="high", actor="user:proposal-prevalidation-user"
    )
    blobs = BlobServiceImpl(harness.engine, tmp_path)
    content = {"utf8": b"\xff", "binary": b"%PDF-1.7\n%%EOF"}.get(fault, b"Read {{ row.value }}.")
    if fault == "oversized":
        content = b"x" * (BLOB_INLINE_PER_REF_BYTE_CAP + 1)
    with fenced_operation_context(harness.engine, session_id, operation_kind=SessionOperationKind.CREATE) as context:
        file = await blobs.create_blob(
            session_id,
            "review.pdf" if fault == "binary" else "review.txt",
            content,
            "application/pdf" if fault == "binary" else "text/plain",
            session_operation_context=context,
            origin=UserRequest(),
        )
        independent = await blobs.create_blob(
            session_id, "other.txt", b"Summarize {{ row.value }}.", "text/plain", session_operation_context=context, origin=UserRequest()
        )
    args = _inline_prompt_pipeline_args(tmp_path, "Read {{ row.value }}.")
    node = args["nodes"][0]
    node["options"]["prompt_template"] = "Read {{ row.value }}."
    other = deepcopy(node)
    other.update(id="other", input="next")
    other["options"]["response_field"] = "other_response"
    other["options"]["prompt_template"] = {"mode": "inline_content", "blob_ref": str(independent.id), "sha256": independent.content_hash}
    node["on_success"] = "next"
    node["options"][field] = {
        "mode": "inline_content",
        "blob_ref": str(file.id),
        "sha256": "f" * 64 if fault == "hash" else file.content_hash,
    }
    args["nodes"].append(other)
    for step in args["nodes"]:
        step["options"] = deep_thaw(_options_with_default_llm_reviews(node_id=step["id"], plugin="llm", options=step["options"]))
    if fault == "malformed":
        del node["options"][field]["sha256"]
    args["outputs"][0]["name"] = args["outputs"][0].pop("sink_name")
    args["metadata"]["description"] = ""
    args["sources"] = {"source": args.pop("source")}
    state = CompositionState.from_dict({**args, "version": 1})
    data = state.to_dict()
    saved = await harness.sessions.save_composition_state(
        session_id,
        CompositionStateData(
            nodes=data["nodes"], sources=data["sources"], outputs=data["outputs"], edges=[], metadata_=data["metadata"], is_valid=False
        ),
        provenance="session_seed",
    )
    if fault == "deleted":
        with fenced_operation_context(harness.engine, session_id) as context:
            await blobs.delete_blob(file.id, session_operation_context=context, origin=UserRequest())
    elif fault in {"pending", "damaged_row"}:
        with harness.engine.begin() as conn:
            change = {"status": "pending"} if fault == "pending" else {"mime_type": "application/octet-stream"}
            conn.execute(update(blobs_table).where(blobs_table.c.id == str(file.id)).values(**change))

    responses = []
    if turn == "edit":
        wire = encode_semantic_arguments(
            "patch_node_options",
            harness.service._planner_dialect,
            {"node_id": "other", "patch": {"system_prompt": "Use concise sentences."}},
        )
        responses.append(_raw_tool_turn("call_edit", "patch_node_options", wire))
    if turn == "advisor":
        harness.service._advisor_checkpoint._run_advisor_checkpoint = AsyncMock(
            spec=AdvisorCheckpointOwner._run_advisor_checkpoint,
            return_value=AdvisorCheckpointVerdict(
                ok=True, blocking=True, findings_text="FLAGGED: requested behavior was removed", note="Requested behavior was removed"
            ),
        )
    provider = _ScriptedProvider(*responses)
    with (
        fenced_operation_context(
            harness.engine, session_id, owner_instance_id=harness.sessions.session_operation_owner_instance_id
        ) as context,
        patch("litellm.acompletion", new=provider.complete),
        structlog.testing.capture_logs() as events,
        pytest.raises(AuditIntegrityError, match="storage MIME set") if fault == "damaged_row" else nullcontext(),
    ):
        coordinator = RequiredWorkCoordinator(
            RequiredWorkAuthority(RequiredAuthorityKind.SYNCHRONOUS_COMPOSE, context, invocation_id=str(uuid4()))
        )
        work = RequiredWorkBinding(coordinator, 0, 0, RequiredWorkRole.TURN)
        result = await harness.service.compose(
            "Check the pipeline and describe the next step.",
            [],
            state,
            current_state_id=str(saved.id),
            session_id=harness.session_id,
            user_id="proposal-prevalidation-user",
            user_message_id=harness.user_message_id,
            session_operation_context=context,
            required_work=work,
            provider_owner=ProviderInvocationOwner(service=harness.sessions, required_work=work),
        )
    if fault == "damaged_row":
        return
    coordinator.assert_completed()
    assert result.runtime_preflight is not None and not result.runtime_preflight.is_valid
    assert f"node:summarize.options.{field}" in result.message
    if turn == "edit":
        assert result.state.nodes[-1].options["system_prompt"] == "Use concise sentences."
    if turn == "advisor":
        assert any(event.get("path") == "advisor_terminal" for event in events)
    cards = await harness.sessions.list_interpretation_events(session_id, status="pending")
    assert [card.affected_node_id for card in cards if card.kind is InterpretationKind.LLM_PROMPT_TEMPLATE] == ["other"]
    assert any(card.kind is InterpretationKind.LLM_MODEL_CHOICE and card.affected_node_id == "other" for card in cards)
    skips = [event for event in events if event["event"] == "composer_interpretation.surface_skipped"]
    assert [(event["affected_node_id"], event["error_class"]) for event in skips] == [
        ("summarize", "PromptFileTooLargeError" if fault == "oversized" else "PromptFileReviewStale")
    ]


@pytest.mark.asyncio
async def test_ready_pipeline_custody_reuse_writes_no_creation_receipt(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    harness = _harness(tmp_path, engine=create_session_engine(f"sqlite:///{tmp_path / 'sessions.db'}"))
    args = _inline_pipeline_args(tmp_path)
    turns = []
    for call_id, fail_audit in (("call_first_custody", True), ("call_reused_custody", False)):
        with (
            monkeypatch.context() as turn,
            fenced_operation_context(
                harness.engine, harness.session_id, owner_instance_id=harness.sessions.session_operation_owner_instance_id
            ) as context,
        ):
            attempt_id = await _compose_effect_receipt_case(
                harness,
                tmp_path,
                turn,
                context=context,
                call_id=call_id,
                tool_name="set_pipeline",
                arguments=args,
                fail_audit=fail_audit,
                refuse_proposal=fail_audit,
            )
        with harness.engine.connect() as connection:
            table = EFFECT_RECEIPTS.reflect_table(connection)
            receipts = [] if table is None else connection.execute(select(table).where(table.c.session_id == harness.session_id)).all()
        resources = _effect_resources(harness, {"candidate.csv": b"value\n42\n"})
        turns.append((attempt_id, resources, receipts))

    (first_attempt, first_resources, first_receipts), (retry_attempt, retry_resources, retry_receipts) = turns
    assert retry_resources == first_resources
    assert retry_attempt != first_attempt
    (proposal,) = await harness.sessions.list_composition_proposals(UUID(harness.session_id), status="pending")
    assert proposal.tool_call_id == "call_reused_custody"
    assert proposal.arguments_json["source"]["blob_id"] == first_resources[0].blob_id
    assert [row.effect_kind for row in first_receipts] == ["approval_custody"]
    assert retry_receipts == first_receipts


@pytest.mark.asyncio
async def test_compose_blob_creation_refuses_user_request_origin(tmp_path: Path) -> None:
    harness = _harness(tmp_path)
    service = BlobServiceImpl(harness.engine, tmp_path)
    snapshot = PluginAvailabilitySnapshot.for_trained_operator(harness.catalog)
    catalog = PolicyCatalogView.for_trained_operator(harness.catalog, snapshot)
    read_context = ToolContext(catalog=catalog, plugin_snapshot=snapshot)
    assert read_context.catalog is catalog
    with fenced_operation_context(harness.engine, harness.session_id) as compose:
        await harness.sessions.begin_provider_attempt(session_operation_context=compose, source="composer")
        with pytest.raises(AuditIntegrityError, match="User effect origin has Composer provider custody"):
            await EFFECT_RECEIPTS.create_test_blob(service, compose, created_by="user")
    assert _effect_resources(harness, {}) == ()
    with fenced_operation_context(harness.engine, harness.session_id, operation_kind=SessionOperationKind.CREATE) as create:
        allowed = await EFFECT_RECEIPTS.create_test_blob(service, create, created_by="user")
    assert _effect_resources(harness, {"notes.txt": b"Original notes.\n"}) == (EffectResource(str(allowed.id), b"Original notes.\n"),)


@pytest.mark.asyncio
async def test_effect_receipt_foreign_key_refuses_another_sessions_attempt(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    harness = _harness(tmp_path, engine=create_session_engine(f"sqlite:///{tmp_path / 'sessions.db'}"))
    other = await harness.sessions.create_session("proposal-prevalidation-user", "Other session", "local")
    call_id = "call_attempt_binding"
    args = {"filename": "notes.txt", "mime_type": "text/plain", "content": "Session notes.\n"}
    with fenced_operation_context(
        harness.engine, harness.session_id, owner_instance_id=harness.sessions.session_operation_owner_instance_id
    ) as context:
        own_attempt = await _compose_effect_receipt_case(
            harness, tmp_path, monkeypatch, context=context, call_id=call_id, tool_name="create_blob", arguments=args, fail_audit=False
        )
    foreign_attempt = str(uuid4())
    with harness.engine.begin() as connection:
        assert connection.exec_driver_sql("PRAGMA foreign_keys").scalar_one() == 1
        attempts = quota_provider_attempts_table
        parent = connection.execute(select(attempts).where(attempts.c.attempt_id == own_attempt)).mappings().one()
        assert parent["session_id"] == harness.session_id
        connection.execute(
            insert(attempts).values(
                {**parent, "attempt_id": foreign_attempt, "session_id": str(other.id), "settled_at": None, "ledger_entry_id": None}
            )
        )
        table = EFFECT_RECEIPTS.reflect_table(connection)
        assert table is not None, "Expected a receipt table with same-session provider attempt custody"
        own_receipt = (table.c.session_id == harness.session_id, table.c.tool_call_id == call_id)
        statement = update(table).where(*own_receipt)
        assert connection.execute(statement.values(provider_attempt_id=own_attempt)).rowcount == 1
        with connection.begin_nested(), pytest.raises(IntegrityError, match="FOREIGN KEY constraint failed"):
            connection.execute(statement.values(provider_attempt_id=foreign_attempt))
        assert connection.execute(select(table.c.provider_attempt_id).where(*own_receipt)).scalar_one() == own_attempt
        inspector = inspect(connection)
        assert ["attempt_id", "session_id"] in [
            constraint["column_names"] for constraint in inspector.get_unique_constraints(attempts.name)
        ]
        assert (["provider_attempt_id", "session_id"], ["attempt_id", "session_id"]) in [
            (fk["constrained_columns"], fk["referred_columns"])
            for fk in inspector.get_foreign_keys(table.name)
            if fk["referred_table"] == attempts.name
        ]


@pytest.mark.asyncio
async def test_p4_fault_settles_worker_job_without_redispatching_received_batch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app, sessions, engine, _fake = _file_app(tmp_path)
    settings = _make_settings(tmp_path)
    app.state.settings = settings
    monkeypatch.setattr(
        "elspeth.web.composer.service.compute_availability",
        lambda **_kwargs: ComposerAvailability(available=True, model=settings.composer_model, provider="test"),
    )
    composer = ComposerServiceImpl.for_trained_operator(
        app.state.catalog_service, settings, sessions_service=sessions, session_engine=engine
    )
    app.state.composer_service = composer
    monkeypatch.setattr(composer._advisor_checkpoint, "_run_advisor_checkpoint", _clean_advisor_checkpoint)
    worker = app.state.composer_async_worker
    authority = app.state.composer_async_operation_authority
    provider_calls: list[str] = []
    dispatches: list[str] = []
    call_id = "call_initial_file"
    dispatch = tool_batch.dispatch_with_audit

    async def completion(**_kwargs: Any) -> Any:
        provider_calls.append(call_id)
        arguments = {"filename": f"{call_id}.txt", "mime_type": "text/plain", "content": "Notes.\n"}
        wire = encode_semantic_arguments("create_blob", composer._planner_dialect, arguments)
        return _raw_fake_llm_response(tool_calls=({"id": call_id, "name": "create_blob", "arguments": wire},))

    async def count_dispatch(**kwargs: Any) -> Any:
        dispatches.append(kwargs["audit"].tool_call_id)
        return await dispatch(**kwargs)

    monkeypatch.setattr("litellm.acompletion", completion)
    monkeypatch.setattr(tool_batch, "dispatch_with_audit", count_dispatch)
    faults = fault_chat_insert(
        monkeypatch,
        sessions,
        lambda fields: fields["role"] == "tool" and fields["tool_call_id"] in {"call_initial_file", "call_recompose_file"},
    )
    try:
        session = await sessions.create_session("alice", "File changes", settings.auth_provider)
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            source = tmp_path / "blobs" / str(session.id) / "existing.csv"
            source.parent.mkdir(parents=True, exist_ok=True)
            source.write_text("value\n1\n", encoding="utf-8")
            state = _incremental_base_state(tmp_path, str(session.id)).to_dict()
            with fenced_operation_context(engine, session.id, owner_instance_id=sessions.session_operation_owner_instance_id) as context:
                saved = await sessions.save_composition_state(
                    session.id,
                    CompositionStateData(
                        sources=state["sources"],
                        nodes=state["nodes"],
                        edges=state["edges"],
                        outputs=state["outputs"],
                        metadata_=state["metadata"],
                    ),
                    provenance="session_seed",
                    session_operation_context=context,
                )
            url = f"/api/sessions/{session.id}"
            operation_id = str(uuid4())
            request = {"content": "Save my notes.", "state_id": str(saved.id), "operation_id": operation_id}
            accepted = await client.post(f"{url}/messages", json=request)
            assert accepted.status_code == 202, accepted.text
            await worker.run_until_idle()
            terminal = authority.get(session_id=session.id, operation_id=operation_id)
            assert terminal is not None
            assert terminal.status == "failed" and terminal.failure_code == "http_error"
            assert terminal.result_json is not None
            assert ComposerOperationError.model_validate_json(terminal.result_json).error_type == "audit_integrity_error"
            assert terminal.attempt == 1
            assert terminal.user_message_id is not None
            jobs = composer_async_operations_table.c
            with engine.connect() as connection:
                assert connection.execute(select(jobs.request_json).where(jobs.operation_id == operation_id)).one() == (None,)
                assert connection.execute(select(blobs_table.c.filename)).scalars().all() == ["call_initial_file.txt"]
            assert len(faults) == 1
            assert provider_calls == dispatches == ["call_initial_file"]
            assert read_tool_audit(engine, str(session.id), call_id)[:2] == ([], [])

            # Re-deliver the same ingress. A new scan and reap must retain its terminal receipt.
            replay = await client.post(f"{url}/messages", json=request)
            assert replay.status_code == 202, replay.text
            assert await worker.reap_once() == 0
            await worker.run_until_idle()
            assert authority.get(session_id=session.id, operation_id=operation_id) == terminal
            assert provider_calls == dispatches == ["call_initial_file"]

            # An explicit Recompose starts a new physical provider attempt.
            call_id = "call_recompose_file"
            recompose_id = str(uuid4())
            retry = await client.post(
                f"{url}/recompose",
                json={"operation_id": recompose_id, "expected_user_message_id": str(terminal.user_message_id), "state_id": str(saved.id)},
            )
            assert retry.status_code == 202, retry.text
            await worker.run_until_idle()
            recompose = authority.get(session_id=session.id, operation_id=recompose_id)
            assert recompose is not None and recompose.status == "failed" and recompose.result_json is not None
            assert ComposerOperationError.model_validate_json(recompose.result_json).error_type == "audit_integrity_error"
            assert len(faults) == 2
            assert provider_calls == dispatches == ["call_initial_file", "call_recompose_file"]
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_new_provider_attempt_cannot_reuse_id_owned_only_by_effect_receipt(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    harness = _harness(tmp_path, engine=create_session_engine(f"sqlite:///{tmp_path / 'sessions.db'}"))
    call_id = "call_file"
    args = {"filename": "notes.txt", "mime_type": "text/plain", "content": "Session notes.\n"}
    with (
        monkeypatch.context() as first_fault,
        fenced_operation_context(
            harness.engine, harness.session_id, owner_instance_id=harness.sessions.session_operation_owner_instance_id
        ) as context,
    ):
        first_attempt = await _compose_effect_receipt_case(
            harness, tmp_path, first_fault, context=context, call_id=call_id, tool_name="create_blob", arguments=args, fail_audit=True
        )
    resources = _effect_resources(harness, {"notes.txt": b"Session notes.\n"})
    assert read_tool_audit(harness.engine, harness.session_id, call_id)[:2] == ([], [])
    assert await harness.sessions.list_composition_proposals(UUID(harness.session_id)) == []
    assert await harness.sessions.list_interpretation_events(UUID(harness.session_id), status="all") == []
    wire = encode_semantic_arguments("create_blob", harness.service._planner_dialect, {**args, "filename": "other.txt"})
    returned_batch: list[str] = []
    requests: list[list[dict[str, Any]]] = []

    async def completion(**kwargs: Any) -> Any:
        requests.append(kwargs["messages"])
        if not returned_batch:
            returned_batch.append(admitted_provider_attempt(harness.engine, context))
            return _raw_fake_llm_response(tool_calls=({"id": call_id, "name": "create_blob", "arguments": wire},))
        return _raw_fake_llm_response(content="Done.")

    monkeypatch.setattr("litellm.acompletion", completion)
    with fenced_operation_context(
        harness.engine, harness.session_id, owner_instance_id=harness.sessions.session_operation_owner_instance_id
    ) as context:
        result = await harness.service.compose(
            "Save another file.",
            [],
            _incremental_base_state(tmp_path),
            session_id=harness.session_id,
            user_id="proposal-prevalidation-user",
            user_message_id=harness.user_message_id,
            session_operation_context=context,
        )
    (second_attempt,) = returned_batch
    assert second_attempt != first_attempt
    # The call is discarded unread and the model is asked again.
    assert len(requests) == 2 and result.tool_invocations == ()
    assert requests[1][:-1] == requests[0] and requests[1][-1]["role"] == "user"
    assert "other.txt" not in json.dumps(requests[1][-1])
    assert _effect_resources(harness, {"notes.txt": b"Session notes.\n"}) == resources


@pytest.mark.asyncio
@pytest.mark.parametrize("inline_kind", ["source", "prompt"])
async def test_proposal_custody_refuses_retained_inline_preparations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, inline_kind: str
) -> None:
    harness = _harness(tmp_path)
    arguments = (
        _inline_pipeline_args(tmp_path) if inline_kind == "source" else _inline_prompt_pipeline_args(tmp_path, "Summarize {{ row.value }}.")
    )
    prepare = tool_batch.prepare_pipeline_custody
    dispatch = tool_batch.dispatch_with_audit
    original_violations: list[AuditIntegrityError] = []

    def retain_inline_arguments(arguments, *args, **kwargs):
        custody = prepare(arguments, *args, **kwargs)
        return replace(custody, arguments=stand_in_custody_safe(arguments.value))

    async def observe_dispatch(**kwargs):
        try:
            return await dispatch(**kwargs)
        except AuditIntegrityError as error:
            original_violations.append(error)
            raise

    monkeypatch.setattr(tool_batch, "prepare_pipeline_custody", retain_inline_arguments)
    monkeypatch.setattr(tool_batch, "dispatch_with_audit", observe_dispatch)
    monkeypatch.setattr("litellm.acompletion", _ScriptedProvider(_raw_tool_turn("retained-inline", "set_pipeline", arguments)).complete)
    with _approval_job(harness) as context:
        coordinator = RequiredWorkCoordinator(
            RequiredWorkAuthority(RequiredAuthorityKind.SYNCHRONOUS_COMPOSE, context, invocation_id=str(uuid4()))
        )
        work = RequiredWorkBinding(coordinator, 0, 0, RequiredWorkRole.TURN)
        with pytest.raises(ComposerToolFailure) as caught:
            await harness.service.compose(
                "Build a reviewed pipeline with its files.",
                [],
                _incremental_base_state(tmp_path),
                session_id=harness.session_id,
                user_id="proposal-prevalidation-user",
                user_message_id=harness.user_message_id,
                session_operation_context=context,
                required_work=work,
                provider_owner=ProviderInvocationOwner(service=harness.sessions, required_work=work),
            )
        coordinator.assert_completed()
    (original,) = original_violations
    assert type(original) is AuditIntegrityError
    assert str(original) == "Custody-safe proposal retains prepared inline files"
    assert caught.value.original_exception is caught.value.__cause__ is original
    assert [call.tool_call_id for call in caught.value.tool_invocations] == ["retained-inline"]
    assert await harness.sessions.list_composition_proposals(UUID(harness.session_id)) == []
    assert _count_rows(harness.engine, proposal_events_table) == _count_rows(harness.engine, composition_states_table) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("inline_kind", ["source", "prompt"])
async def test_turn_reraises_original_retained_inline_custody_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, inline_kind: str
) -> None:
    app, sessions, engine, _fake = _file_app(tmp_path)
    settings = _make_settings(tmp_path)
    app.state.settings = settings
    monkeypatch.setattr(
        "elspeth.web.composer.service.compute_availability",
        lambda **_kwargs: ComposerAvailability(available=True, model=settings.composer_model, provider="test"),
    )
    composer = ComposerServiceImpl.for_trained_operator(
        app.state.catalog_service, settings, sessions_service=sessions, session_engine=engine
    )
    app.state.composer_service = composer
    monkeypatch.setattr(composer._advisor_checkpoint, "_run_advisor_checkpoint", _clean_advisor_checkpoint)
    call_id = "retained-inline"
    prompt = "Summarize {{ row.value }}."
    original_violations: list[AuditIntegrityError] = []
    try:
        session = await sessions.create_session("alice", "File changes", settings.auth_provider)
        sid = str(session.id)
        source = tmp_path / "blobs" / sid / "existing.csv"
        source.parent.mkdir(parents=True)
        source.write_text("value\n1\n", encoding="utf-8")
        arguments = _inline_pipeline_args(tmp_path) if inline_kind == "source" else _inline_prompt_pipeline_args(tmp_path, prompt)
        for output in arguments["outputs"]:
            output["options"]["path"] = output["options"]["path"].replace(_PROPOSAL_SESSION_ID, sid)
        await sessions.update_composer_preferences(session.id, trust_mode="explicit_approve", density_default="high", actor="user:alice")
        state = _incremental_base_state(tmp_path, sid).to_dict()
        with fenced_operation_context(engine, session.id, owner_instance_id=sessions.session_operation_owner_instance_id) as context:
            baseline = await sessions.save_composition_state(
                session.id,
                CompositionStateData(
                    sources=state["sources"],
                    nodes=state["nodes"],
                    edges=state["edges"],
                    outputs=state["outputs"],
                    metadata_=state["metadata"],
                ),
                provenance="session_seed",
                session_operation_context=context,
            )
        event_count = _count_rows(engine, proposal_events_table)
        state_count = _count_rows(engine, composition_states_table)
        prepare = tool_batch.prepare_pipeline_custody
        build = tool_batch.build_set_pipeline_candidate
        dispatch = tool_batch.dispatch_with_audit
        preparations = []

        def remember_preparation(arguments, prepared, **kwargs):
            custody = prepare(arguments, prepared, **kwargs)
            preparations.append((custody, prepared, kwargs["prompt_blobs"]))
            return custody

        def retain_preparation(arguments, state, context, **admitted):
            candidate = build(arguments, state, context, **admitted)
            if not preparations:
                return candidate
            ((custody, prepared, prompts),) = preparations
            assert arguments == custody.arguments.to_wire()
            assert composer_authority_hash(arguments) == custody.arguments_digest.value
            assert candidate.prepared_inline_blob is None and not candidate.prepared_prompt_blobs
            assert (prepared is not None, bool(prompts)) == (inline_kind == "source", inline_kind == "prompt")
            return replace(candidate, prepared_inline_blob=prepared, prepared_prompt_blobs=prompts)

        async def observe_dispatch(**kwargs):
            try:
                return await dispatch(**kwargs)
            except AuditIntegrityError as error:
                original_violations.append(error)
                raise

        monkeypatch.setattr(tool_batch, "prepare_pipeline_custody", remember_preparation)
        monkeypatch.setattr(tool_batch, "build_set_pipeline_candidate", retain_preparation)
        monkeypatch.setattr(tool_batch, "dispatch_with_audit", observe_dispatch)
        monkeypatch.setattr("litellm.acompletion", _ScriptedProvider(_raw_tool_turn(call_id, "set_pipeline", arguments)).complete)
        async with _running_job(app, sessions, session.id, kind="compose_message", content="Build a reviewed pipeline.") as job:
            with pytest.raises(AuditIntegrityError, match="Custody-safe proposal retains prepared inline files") as caught:
                await _run(app, job)
            assert type(caught.value) is AuditIntegrityError
            (original,) = original_violations
            assert caught.value is original
            assert job.observation.audit_cohort_durable
            fence = job.lease.context.fence
            responses, evidence, _ = read_tool_audit(engine, sid, call_id, expected_fence=fence)
            assert responses == []
            assert {item.status for item in evidence} == {"tool_failure", "plugin_crash"}
        assert await sessions.list_composition_proposals(session.id) == []
        assert await sessions.get_current_state(session.id) == baseline
        assert _count_rows(engine, proposal_events_table) == event_count
        assert _count_rows(engine, composition_states_table) == state_count

        receipts = composer_tool_effect_receipts_table.c
        with engine.connect() as conn:
            receipt = conn.execute(select(composer_tool_effect_receipts_table).where(receipts.session_id == sid)).one()
            assert receipt.tool_call_id == call_id and receipt.proposal_locator is not None
            assert (receipt.settled_at, receipt.settlement_kind, receipt.settlement_evidence_id, receipt.settlement_message_id) == (
                None,
                None,
                None,
                None,
            )
            blob = conn.execute(select(blobs_table).where(blobs_table.c.session_id == sid)).one()
        assert blob.id == receipt.blob_id and blob.status == "ready"
        expected = ("candidate.csv", b"value\n42\n") if inline_kind == "source" else ("prompt.txt", prompt.encode())
        assert (blob.filename, Path(blob.storage_path).read_bytes()) == expected
        readiness = ReadinessService(
            execution_service=_ExecutionServiceDouble(_OK),
            session_service=sessions,
            scoped_secret_resolver=app.state.scoped_secret_resolver,
        )
        with fenced_operation_context(
            engine,
            session.id,
            operation_kind=SessionOperationKind.BLOB_READ,
            owner_instance_id=sessions.session_operation_owner_instance_id,
        ) as context:
            snapshot = await readiness.compute_snapshot(session_id=session.id, user_id="alice", session_operation_context=context)
        assert snapshot.composer_effect_receipts == ComposerEffectReadiness(audited_partial=1)
        (finding,) = await sessions.unsettled_effect_receipts(session.id)
        assert (finding.tool_call_id, finding.blob_id) == (call_id, blob.id)
        assert (finding.operation_id, finding.operation_epoch) == (fence.operation_id, fence.operation_epoch)
        # The required turn drain retained failure evidence. The publication receipt is still pending.
        assert finding.outcome == "audited_partial"
        exported = await sessions.export_session_audit(session.id)
        assert exported.composer_effect_receipts == (finding,)
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_create_blob_refuses_dispatch_without_current_provider_attempt(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    harness = _harness(tmp_path, engine=create_session_engine(f"sqlite:///{tmp_path / 'sessions.db'}"))
    evidence: list[TurnEvidence] = []
    attempted: list[str] = []

    def reject_confirmation(turn: TurnEvidence, *_args: Any) -> bool:
        entered()
        evidence.append(turn)
        assert turn.current_call_id("primary") is None
        return False

    async def completion(**_kwargs: Any) -> Any:
        if attempted:
            return _raw_fake_llm_response(content="Done.")
        attempted.append(admitted_provider_attempt(harness.engine, context))
        args = {"filename": "notes.txt", "mime_type": "text/plain", "content": "Session notes.\n"}
        wire = encode_semantic_arguments("create_blob", harness.service._planner_dialect, args)
        return _raw_fake_llm_response(tool_calls=({"id": "call_create_file", "name": "create_blob", "arguments": wire},))

    monkeypatch.setattr(TurnEvidence, "confirm_delivery", reject_confirmation)
    monkeypatch.setattr("litellm.acompletion", completion)
    with (
        fenced_operation_context(
            harness.engine, harness.session_id, owner_instance_id=harness.sessions.session_operation_owner_instance_id
        ) as context,
        require_stage_entry() as entered,
        pytest.raises(ComposerToolFailure) as failure,
    ):
        await harness.service.compose(
            "Save my notes.",
            [],
            _incremental_base_state(tmp_path),
            session_id=harness.session_id,
            user_id="proposal-prevalidation-user",
            user_message_id=harness.user_message_id,
            session_operation_context=context,
        )
    assert type(failure.value.original_exception) is AuditIntegrityError
    assert failure.value.__cause__ is failure.value.original_exception
    assert str(failure.value.original_exception) == "Composer effect requires the current primary provider attempt"
    assert [call.tool_call_id for call in failure.value.tool_invocations] == ["call_create_file"]
    assert len(attempted) == len(evidence) == 1
    assert _effect_resources(harness, {}) == ()


@contextmanager
def _record_phase3_outcomes(service: ComposerServiceImpl) -> Iterator[list[tuple[Any, ...]]]:
    """Capture each real dispatch result without storing test state on the service."""
    batches: list[tuple[Any, ...]] = []
    dispatch = service._dispatch_tool_batch

    async def record(*args: Any, **kwargs: Any) -> Any:
        result = await dispatch(*args, **kwargs)
        batches.append(result[0].tool_outcomes)
        return result

    with patch.object(service, "_dispatch_tool_batch", new=record):
        yield batches


@pytest.mark.asyncio
async def test_semantic_rejection_reaches_next_model_turn_then_repair_creates_one_proposal(tmp_path: Path) -> None:
    harness = _harness(tmp_path)
    state = _incremental_base_state(tmp_path)
    invalid = _valid_pipeline_args(tmp_path, metadata_name="invalid-plugin")
    invalid["source"]["plugin"] = "uninstalled_canary_plugin"
    repaired = _valid_pipeline_args(tmp_path, metadata_name="repaired")
    llm = _ScriptedProvider(
        _raw_tool_turn("call_invalid", "set_pipeline", invalid),
        _raw_tool_turn("call_repaired", "set_pipeline", repaired),
        _raw_fake_llm_response(content="The repaired proposal is pending approval."),
    )

    with (
        patch("litellm.acompletion", new=llm.complete),
        _record_phase3_outcomes(harness.service) as outcome_batches,
    ):
        result = await harness.service.compose(
            "Build a reviewed pipeline.",
            [],
            state,
            session_id=harness.session_id,
            user_id="proposal-prevalidation-user",
            user_message_id=harness.user_message_id,
        )

    proposals = await harness.sessions.list_composition_proposals(UUID(harness.session_id))
    assert len(proposals) == 1
    assert proposals[0].tool_call_id == "call_repaired"
    assert result.state is state
    assert _count_rows(harness.engine, composition_proposals_table) == 1
    assert _count_rows(harness.engine, composition_states_table) == 0
    assert _count_rows(harness.engine, blobs_table) == 0

    proposal_outcome = outcome_batches[-1][0]
    assert isinstance(proposal_outcome.response, ToolResult)
    assert proposal_outcome.post_version == state.version

    second_call_tools = [message for message in llm.message_snapshots[1] if message.get("role") == "tool"]
    assert second_call_tools
    invalid_feedback = next(message for message in second_call_tools if message["tool_call_id"] == "call_invalid")
    invalid_payload = json.loads(invalid_feedback["content"])
    assert invalid_payload["success"] is False
    assert invalid_payload["version"] == state.version
    # A payload-free rejection acquires only independent proposal-status fields.
    # Its message and code remain in validation, including after serialization.
    assert invalid_payload["validation"]["errors"][0]["error_code"] == "plugin_not_installed"
    assert "candidate_data" not in invalid_payload["data"]
    assert set(invalid_payload["data"]) == {"status", "applied", "candidate_version", "message"}
    assert invalid_payload["data"]["status"] == "PREVALIDATION_REJECTED"
    assert invalid_payload["data"]["applied"] is False
    assert invalid_payload["validation"]["errors"][0]["component"] == "rejected_mutation"
    persisted_invalid_feedback = _persisted_tool_content(harness, "call_invalid")
    # Positive control: the model-authored plugin name is present in the
    # unredacted in-memory audit of the rejected call ...
    invalid_invocation = next(inv for inv in result.tool_invocations if inv.tool_call_id == "call_invalid")
    assert "uninstalled_canary_plugin" in invalid_invocation.arguments_canonical
    # ... and never reaches the persisted tool row. The rejection message stays
    # redacted; the closed, registered rejection code persists (S0: error_code
    # survives redaction; it used to be summarized to <redacted-response-text>).
    assert "uninstalled_canary_plugin" not in persisted_invalid_feedback
    assert json.loads(persisted_invalid_feedback)["validation"]["errors"][0]["error_code"] == "plugin_not_installed"

    assert len(result.tool_invocations) == 2
    assert result.tool_invocations[0].version_after == state.version
    assert result.tool_invocations[1].version_after == state.version


@pytest.mark.asyncio
async def test_postbuilder_inline_custody_quota_refusal_preserves_state_and_candidate_feedback(tmp_path: Path) -> None:
    harness = _harness(tmp_path)
    state = _incremental_base_state(tmp_path)
    assert state.validate().errors
    arguments = _inline_pipeline_args(tmp_path)
    llm = _ScriptedProvider(
        _raw_tool_turn("call_quota", "set_pipeline", arguments),
        _raw_fake_llm_response(content="The inline candidate needs available session storage before retrying."),
    )
    files_before = tuple(sorted(path.relative_to(tmp_path) for path in tmp_path.rglob("*") if path.is_file()))
    with (
        patch("litellm.acompletion", new=llm.complete),
        patch("elspeth.web.composer.tool_batch._try_finalize_proposal_custody", autospec=True, return_value="quota_exceeded") as settle,
    ):
        result = await harness.service.compose(
            "Build a reviewed inline pipeline.",
            [],
            state,
            session_id=harness.session_id,
            user_id="proposal-prevalidation-user",
            user_message_id=harness.user_message_id,
        )
    settle.assert_awaited_once()
    assert result.state is state
    assert result.state.version == state.version
    assert _count_rows(harness.engine, composition_proposals_table) == 0
    assert _count_rows(harness.engine, composition_states_table) == 0
    assert _count_rows(harness.engine, blobs_table) == 0
    assert tuple(sorted(path.relative_to(tmp_path) for path in tmp_path.rglob("*") if path.is_file())) == files_before
    assert len(llm.message_snapshots) == 2
    message = next(message for message in llm.message_snapshots[1] if message.get("tool_call_id") == "call_quota")
    payload = json.loads(message["content"])
    assert payload["success"] is False
    assert payload["version"] == state.version
    assert payload["affected_nodes"] == []
    assert "validation_delta" not in payload
    assert [(entry["error_code"], entry["rejected_component"]) for entry in payload["validation"]["errors"]] == [
        ("blob_quota_exceeded", "source")
    ]
    assert payload["data"]["status"] == "PREVALIDATION_REJECTED"
    persisted = json.loads(_persisted_tool_content(harness, "call_quota"))
    assert persisted["validation"]["errors"][0]["error_code"] == "blob_quota_exceeded"


@pytest.mark.asyncio
async def test_final_profile_rejection_is_unapplied_audited_and_repairable(tmp_path: Path) -> None:
    harness = _harness(tmp_path)
    state = _incremental_base_state(tmp_path)
    invalid = _valid_pipeline_args(tmp_path, metadata_name="final-profile-reject")
    repaired = _valid_pipeline_args(tmp_path, metadata_name="profile-repaired")
    snapshot = PluginAvailabilitySnapshot.for_trained_operator(harness.catalog)
    catalog = _FinalRejectingCatalog.for_trained_operator(harness.catalog, snapshot)
    failures: list[tuple[str, str]] = []
    responses = [
        _raw_tool_turn("call_final_invalid", "set_pipeline", invalid),
        _raw_tool_turn("call_final_repaired", "set_pipeline", repaired),
        _raw_fake_llm_response(content="The repaired proposal is pending approval."),
    ]
    files_before = tuple(sorted(path.relative_to(tmp_path) for path in tmp_path.rglob("*") if path.is_file()))
    original_record_failure = AntiAnchorTracker.record_failure
    progress_events = []

    async def record_progress(event: Any) -> None:
        progress_events.append(event)

    def _record_failure(tracker: AntiAnchorTracker, tool_name: str, arguments_hash: str) -> None:
        failures.append((tool_name, arguments_hash))
        original_record_failure(tracker, tool_name, arguments_hash)

    async def _llm(**_kwargs: Any) -> _FakeLLMResponse:
        if sdk.await_count == 2:
            assert _count_rows(harness.engine, composition_proposals_table) == 0
            assert _count_rows(harness.engine, composition_states_table) == 0
            assert _count_rows(harness.engine, blobs_table) == 0
            assert builder.call_count == 1
        return responses.pop(0)

    with (
        patch.object(harness.service._policy_context, "build", return_value=(snapshot, catalog)),
        patch("litellm.acompletion", side_effect=_llm) as sdk,
        patch.object(AntiAnchorTracker, "record_failure", new=_record_failure),
        patch(
            "elspeth.web.composer.tool_batch.build_set_pipeline_candidate",
            wraps=real_build_set_pipeline_candidate,
        ) as builder,
    ):
        result = await harness.service.compose(
            "Build a reviewed pipeline.",
            [],
            state,
            session_id=harness.session_id,
            user_id="proposal-prevalidation-user",
            user_message_id=harness.user_message_id,
            progress=record_progress,
        )

    proposals = await harness.sessions.list_composition_proposals(UUID(harness.session_id))
    assert len(proposals) == 1
    assert proposals[0].tool_call_id == "call_final_repaired"
    assert result.state is state
    assert builder.call_count == 2
    assert [tool_name for tool_name, _hash in failures] == ["set_pipeline"]
    assert any("visible blocker" in event.headline for event in progress_events)
    assert not any("has updated the pipeline" in event.headline for event in progress_events)

    message_snapshots = [call.kwargs["messages"] for call in sdk.call_args_list]
    invalid_feedback = next(message for message in message_snapshots[1] if message.get("tool_call_id") == "call_final_invalid")
    invalid_payload = json.loads(invalid_feedback["content"])
    assert invalid_payload["success"] is True
    assert invalid_payload["validation"]["is_valid"] is False
    assert invalid_payload["validation"]["errors"][0]["error_code"] == "profile_complete_state_rejected"
    assert invalid_payload["data"] == {
        "status": "PREVALIDATION_REJECTED",
        "applied": False,
        "candidate_version": state.version + 1,
        "message": (
            "The candidate pipeline failed prevalidation, was not applied, and was not submitted for approval. "
            "Repair the reported validation errors and retry."
        ),
    }
    # The envelope's version is the UNAPPLIED state, so it agrees with the audit
    # rather than contradicting it, and there is no `applied_version` twin under
    # `data` (SYS-R3-3). `candidate_version` is the one fact the envelope lacks.
    assert invalid_payload["version"] == state.version
    assert tuple(invocation.version_after for invocation in result.tool_invocations) == (state.version, state.version)
    assert invalid_payload["data"]["candidate_version"] == invalid_payload["version"] + 1
    # Nothing was applied, so no field may describe a change. Both of these came
    # from the DISCARDED candidate while ``version`` named the unchanged state:
    # ``affected_nodes`` listed the components the candidate would have touched,
    # and the delta against the candidate's prior validation reported
    # ``resolved_errors`` naming errors the unapplied state still has — the
    # field the skill tells the model to act on instead of re-reading state
    # (LLM seat LLM-R3B-1). This is now the APPROVAL_REQUIRED envelope's shape.
    assert invalid_payload["affected_nodes"] == []
    assert "validation_delta" not in invalid_payload
    assert set(invalid_payload) == {"success", "validation", "affected_nodes", "version", "data"}
    # ``validation`` deliberately stays the candidate's: it is the rejection the
    # model repairs from, and the skill now says whose it is. The unapplied
    # state has two errors of its OWN, which is what the departed delta used to
    # report as ``resolved_errors``.
    assert [error["error_code"] for error in invalid_payload["validation"]["errors"]] == ["profile_complete_state_rejected"]
    assert {entry.error_code for entry in state.validate().errors} == {"no_sinks_configured", "source_on_success_dangling"}
    files_after = tuple(sorted(path.relative_to(tmp_path) for path in tmp_path.rglob("*") if path.is_file()))
    assert files_after == files_before


@pytest.mark.asyncio
async def test_inline_candidate_materializes_one_custody_safe_proposal_without_raw_audit_surfaces(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    harness = _harness(tmp_path)
    existing_path = tmp_path / "blobs" / _PROPOSAL_SESSION_ID / "existing.csv"
    existing_path.parent.mkdir(parents=True, exist_ok=True)
    existing_path.write_text("value\n1\n", encoding="utf-8")
    state = CompositionState(
        source=SourceSpec(
            plugin="csv",
            on_success="main",
            options={"path": str(existing_path), "schema": {"mode": "observed"}},
            on_validation_failure="discard",
        ),
        nodes=(),
        edges=(),
        outputs=(),
        metadata=PipelineMetadata(name="existing non-empty pipeline"),
        version=4,
    )
    args = _inline_pipeline_args(tmp_path)
    raw_canary = "private-inline-value-7f45"
    raw_content = f"{raw_canary}\n42\n"
    args["source"]["inline_blob"]["content"] = raw_content
    raw_responses = [
        _raw_fake_llm_response(tool_calls=({"id": "call_inline", "name": "set_pipeline", "arguments": args},)),
        _raw_fake_llm_response(content="The inline pipeline proposal is pending approval."),
    ]
    message_snapshots: list[list[dict[str, Any]]] = []

    async def provider_completion(**kwargs: Any) -> Any:
        message_snapshots.append(deepcopy(kwargs["messages"]))
        return raw_responses.pop(0)

    seeded_at = datetime.now(UTC)
    with harness.engine.begin() as conn:
        conn.execute(
            insert(session_operation_fences_table).values(
                session_id=harness.session_id,
                operation_id=str(uuid4()),
                lease_token=f"seed-{uuid4()}",
                operation_kind=SessionOperationKind.CREATE.value,
                owner_instance_id="proposal-prevalidation-seed",
                operation_epoch=1,
                lease_expires_at=seeded_at,
                released_at=seeded_at,
            )
        )

    compose_lease = await SessionOperationLease.adopt(
        harness.sessions.session_operation_authority,
        _start_approval_job(harness),
        lease_seconds=harness.sessions.session_operation_lease_seconds,
    )
    try:
        with (
            patch("litellm.acompletion", new=provider_completion),
            patch(
                "elspeth.web.composer.tool_batch.build_set_pipeline_candidate",
                wraps=real_build_set_pipeline_candidate,
            ) as builder,
        ):
            result = await harness.service.compose(
                "Build a reviewed pipeline with generated CSV content.",
                [],
                state,
                session_id=harness.session_id,
                user_id="proposal-prevalidation-user",
                user_message_id=harness.user_message_id,
                session_operation_context=compose_lease.context,
            )
    finally:
        await compose_lease.close()

    proposals = await harness.sessions.list_composition_proposals(UUID(harness.session_id))
    assert len(proposals) == 1
    assert proposals[0].tool_call_id == "call_inline"
    assert proposals[0].status == "pending"
    safe_arguments = deep_thaw(proposals[0].arguments_json)
    safe_redacted_arguments = deep_thaw(proposals[0].arguments_redacted_json)
    assert "inline_blob" not in safe_arguments["source"]
    assert "inline_blob" not in safe_redacted_arguments["source"]
    assert UUID(safe_arguments["source"]["blob_id"]).version == 5
    assert safe_redacted_arguments["source"]["blob_id"] == safe_arguments["source"]["blob_id"]
    assert proposals[0].tool_arguments_hash == stable_hash(safe_arguments)
    assert builder.call_count == 3
    assert result.state is state
    assert _count_rows(harness.engine, blobs_table) == 1
    assert _count_rows(harness.engine, composition_states_table) == 0
    with harness.engine.connect() as conn:
        quota_bytes = conn.execute(
            select(func.coalesce(func.sum(blobs_table.c.size_bytes), 0)).where(blobs_table.c.session_id == harness.session_id)
        ).scalar_one()
        blob_row = conn.execute(select(blobs_table)).one()
        event_payloads = tuple(conn.execute(select(proposal_events_table.c.payload)).scalars())
        persisted_messages = tuple(
            conn.execute(
                select(chat_messages_table.c.content, chat_messages_table.c.raw_content, chat_messages_table.c.tool_calls).where(
                    chat_messages_table.c.session_id == harness.session_id
                )
            )
        )
    assert int(quota_bytes) == len(raw_content.encode("utf-8"))
    assert blob_row.id == safe_arguments["source"]["blob_id"]
    assert blob_row.creating_arguments_hash == stable_hash(safe_arguments)
    assert raw_canary not in json.dumps(event_payloads)
    private_rows = [row for row in persisted_messages if row.tool_calls and is_diagnostic_evidence_envelope(row.tool_calls[0])]
    public_rows = [row for row in persisted_messages if row not in private_rows]
    assert raw_canary not in json.dumps(tuple(tuple(row) for row in public_rows))
    assert len(private_rows) == 3
    evidence = [ComposerDiagnosticEvidence.from_envelope(row.tool_calls[0], expected_session_id=harness.session_id) for row in private_rows]
    by_identity = {item.evidence_id: item for item in evidence}
    assert len(by_identity) == len(evidence)
    assert len(result.llm_calls) == 2
    request_ids = {diagnostic_evidence_identity("provider-request", call.call_id) for call in result.llm_calls}
    authoring_id = diagnostic_evidence_identity("tool-authoring", "call_inline")
    assert set(by_identity) == request_ids | {authoring_id}
    # The second request repeats the call with ELSPETH's own marker in place of the
    # file's text. The record checks every repeated call, so it filters that marker.
    for call, disposition in zip(result.llm_calls, ("retained", "filtered"), strict=True):
        request = by_identity[diagnostic_evidence_identity("provider-request", call.call_id)]
        assert request.status == "provider_request"
        assert request.tool_name == "composer_provider_context"
        assert request.tool_call_id == call.call_id
        assert request.arguments.disposition == disposition
        assert request.arguments.content is not None
        assert raw_canary not in request.arguments.content
    assert all(item.operation_id == compose_lease.context.fence.operation_id for item in evidence)
    assert all(item.operation_epoch == compose_lease.context.fence.operation_epoch for item in evidence)
    private = by_identity[authoring_id]
    assert private.tool_call_id == "call_inline"
    assert private.tool_name == "set_pipeline"
    assert private.status == result.tool_invocations[0].status.value
    assert private.arguments.disposition == "retained"
    assert private.arguments.encoding == "json"
    assert private.arguments.content is not None
    assert json.loads(private.arguments.content)["source"]["inline_blob"]["content"] == raw_content
    # Private proposal authority retains the exact source draft for review;
    # published tool history must use the separately redacted projection.
    requirements = safe_arguments["source"]["options"]["interpretation_requirements"]
    assert len(requirements) == 1
    assert requirements[0]["draft"] == raw_content
    assert raw_canary not in json.dumps(safe_redacted_arguments)
    assert len(result.tool_invocations) == 1
    assert result.tool_invocations[0].version_after == state.version
    assert result.tool_invocations[0].arguments_canonical == canonical_json(safe_arguments)
    assert result.tool_invocations[0].arguments_hash == stable_hash(safe_arguments)
    published_reply = {
        "message": result.message,
        "tool_invocations": [
            {
                "result_canonical": invocation.result_canonical,
                "error_message": invocation.error_message,
            }
            for invocation in result.tool_invocations
        ],
    }
    # arguments_canonical above is an internal authority carrier; the public
    # persisted projection is checked independently in public_rows.
    assert raw_canary not in json.dumps(published_reply)
    assert "[redacted inline content held for custody]" not in json.dumps(published_reply)
    assert raw_canary not in caplog.text
    assert "[redacted inline content held for custody]" not in caplog.text
    assert len(message_snapshots) == 2
    assert raw_canary not in json.dumps(message_snapshots[1])
    replayed_arguments = next(
        call["function"]["arguments"]
        for message in message_snapshots[1]
        for call in message.get("tool_calls", ())
        if call["id"] == "call_inline"
    )
    assert json.loads(replayed_arguments) == {"pipeline": safe_redacted_arguments}
    assert result.llm_calls[1].messages_hash == stable_hash(message_snapshots[1])

    blob_service = BlobServiceImpl(harness.engine, tmp_path)
    blob_id = UUID(safe_arguments["source"]["blob_id"])
    pending_delete_lease = await SessionOperationLease.acquire(
        harness.sessions.session_operation_authority,
        session_id=UUID(harness.session_id),
        operation_kind=SessionOperationKind.COMPOSE,
        owner_instance_id=harness.sessions.session_operation_owner_instance_id,
        lease_seconds=harness.sessions.session_operation_lease_seconds,
    )
    try:
        with pytest.raises(BlobPendingProposalError):
            await blob_service.delete_blob(
                blob_id,
                session_operation_context=pending_delete_lease.context,
                origin=UserRequest(),
            )
    finally:
        await pending_delete_lease.close()
    proposal_context = await harness.sessions._run_sync(
        lambda: harness.sessions.session_operation_authority.acquire(
            session_id=UUID(harness.session_id),
            operation_kind=SessionOperationKind.PROPOSAL,
            owner_instance_id=harness.sessions.session_operation_owner_instance_id,
            lease_seconds=harness.sessions.session_operation_lease_seconds,
        )
    )
    try:
        rejected = await harness.sessions.reject_composition_proposal(
            session_id=UUID(harness.session_id),
            proposal_id=proposals[0].id,
            actor="composer-parity-test",
            session_operation_context=proposal_context,
        )
    finally:
        await harness.sessions._run_sync(harness.sessions.session_operation_authority.release, proposal_context)
    assert rejected.status == "rejected"
    assert Path(blob_row.storage_path).exists()
    final_delete_lease = await SessionOperationLease.acquire(
        harness.sessions.session_operation_authority,
        session_id=UUID(harness.session_id),
        operation_kind=SessionOperationKind.COMPOSE,
        owner_instance_id=harness.sessions.session_operation_owner_instance_id,
        lease_seconds=harness.sessions.session_operation_lease_seconds,
    )
    try:
        await blob_service.delete_blob(
            blob_id,
            session_operation_context=final_delete_lease.context,
            origin=UserRequest(),
        )
    finally:
        await final_delete_lease.close()
    assert not Path(blob_row.storage_path).exists()


@pytest.mark.asyncio
async def test_inline_proposal_gap_retry_reuses_one_custody_blob_and_quota_charge(tmp_path: Path) -> None:
    harness = _harness(tmp_path)
    state = _incremental_base_state(tmp_path)
    arguments = _inline_pipeline_args(tmp_path)
    raw_content = "proposal-gap-private-value-2f16\n42\n"
    arguments["source"]["inline_blob"]["content"] = raw_content
    captured_safe_arguments: list[dict[str, Any]] = []

    async def _interrupt_before_proposal(**kwargs: Any) -> Any:
        captured_safe_arguments.append(deepcopy(deep_thaw(kwargs["plan"].proposal.pipeline)))
        raise RuntimeError("simulated interruption before proposal creation")

    first_llm = _ScriptedProvider(_raw_tool_turn("call_gap", "set_pipeline", arguments))
    with (
        patch("litellm.acompletion", new=first_llm.complete),
        patch.object(harness.sessions, "create_pipeline_composition_proposal", new=_interrupt_before_proposal),
        pytest.raises(RuntimeError, match="simulated interruption before proposal creation"),
    ):
        await harness.service.compose(
            "Build a reviewed inline pipeline.",
            [],
            state,
            session_id=harness.session_id,
            user_id="proposal-prevalidation-user",
            user_message_id=harness.user_message_id,
        )

    assert len(captured_safe_arguments) == 1
    assert "inline_blob" not in captured_safe_arguments[0]["source"]
    assert raw_content not in json.dumps(captured_safe_arguments)
    assert _count_rows(harness.engine, blobs_table) == 1
    assert _count_rows(harness.engine, composition_proposals_table) == 0
    with harness.engine.connect() as conn:
        first_blob = conn.execute(select(blobs_table)).one()
        quota_after_interruption = conn.execute(
            select(func.coalesce(func.sum(blobs_table.c.size_bytes), 0)).where(blobs_table.c.session_id == harness.session_id)
        ).scalar_one()
    assert int(quota_after_interruption) == len(raw_content.encode("utf-8"))
    assert Path(first_blob.storage_path).read_bytes() == raw_content.encode("utf-8")

    retry_llm = _ScriptedProvider(
        _raw_tool_turn("call_gap_retry", "set_pipeline", arguments),
        _raw_fake_llm_response(content="The retried inline proposal is pending approval."),
    )
    with patch("litellm.acompletion", new=retry_llm.complete):
        await harness.service.compose(
            "Build a reviewed inline pipeline.",
            [],
            state,
            session_id=harness.session_id,
            user_id="proposal-prevalidation-user",
            user_message_id=harness.user_message_id,
        )

    proposals = await harness.sessions.list_composition_proposals(UUID(harness.session_id))
    assert len(proposals) == 1
    retry_arguments = deep_thaw(proposals[0].arguments_json)
    retry_redacted_arguments = deep_thaw(proposals[0].arguments_redacted_json)
    assert retry_arguments["source"]["blob_id"] == first_blob.id
    assert "inline_blob" not in retry_arguments["source"]
    assert "inline_blob" not in retry_redacted_arguments["source"]
    assert raw_content not in json.dumps(retry_arguments)
    assert _count_rows(harness.engine, blobs_table) == 1
    with harness.engine.connect() as conn:
        retried_blob = conn.execute(select(blobs_table)).one()
        quota_after_retry = conn.execute(
            select(func.coalesce(func.sum(blobs_table.c.size_bytes), 0)).where(blobs_table.c.session_id == harness.session_id)
        ).scalar_one()
    assert retried_blob.id == first_blob.id
    assert retried_blob.creating_arguments_hash == stable_hash(retry_arguments)
    assert int(quota_after_retry) == len(raw_content.encode("utf-8"))
    assert Path(retried_blob.storage_path).read_bytes() == raw_content.encode("utf-8")


def _assert_context_authority_retained(left: Any, right: Any) -> None:
    """Shallow context replacement must retain all 24 non-stage fields."""
    assert left.catalog is right.catalog
    assert left.plugin_snapshot is right.plugin_snapshot
    assert left.session_engine is right.session_engine
    assert left.session_operation_context is right.session_operation_context
    assert left.session_operation_authority is right.session_operation_authority
    assert left.secret_service is right.secret_service
    assert left.secret_wiring_policy is right.secret_wiring_policy
    assert left.baseline is right.baseline
    assert left.current_validation is right.current_validation
    assert left.runtime_preflight is right.runtime_preflight
    assert left.structural_preflight is right.structural_preflight
    assert left.reviewed_source_authority is right.reviewed_source_authority
    assert left.data_dir == right.data_dir
    assert left.require_data_dir_for_paths == right.require_data_dir_for_paths
    assert left.session_id == right.session_id
    assert left.user_id == right.user_id
    assert left.max_blob_storage_per_session_bytes == right.max_blob_storage_per_session_bytes
    assert left.user_message_id == right.user_message_id
    assert left.user_message_content == right.user_message_content
    assert left.composer_model_identifier == right.composer_model_identifier
    assert left.composer_model_version == right.composer_model_version
    assert left.composer_provider == right.composer_provider
    assert left.composer_skill_hash == right.composer_skill_hash
    assert left.executing_proposal_id == right.executing_proposal_id


def _assert_repaired_inline_builder_stages(builder: Any, *, first_valid_call: int, state: CompositionState) -> str:
    """Prove public draft, canonical review and physical blob-backed rebuild."""
    calls = builder.call_args_list[first_valid_call:]
    assert len(calls) == 3
    assert all(len(call.args) == 3 and call.args[1] is state for call in calls)
    # Only the first build admits what the model sent. The rebuilds prepare that same call.
    assert [set(call.kwargs) for call in calls] == [{"admission"}, set(), set()]
    initial, canonical, custody = calls
    initial_arguments, _initial_state, initial_context = initial.args
    canonical_arguments, _canonical_state, canonical_context = canonical.args
    custody_arguments, _custody_state, custody_context = custody.args
    assert initial_context is not canonical_context and canonical_context is not custody_context
    assert initial_context._interpretation_requirements_are_internal is False
    assert canonical_context._interpretation_requirements_are_internal is True
    assert custody_context._interpretation_requirements_are_internal is True
    _assert_context_authority_retained(initial_context, canonical_context)
    _assert_context_authority_retained(canonical_context, custody_context)
    assert initial_context.tool_arguments_hash == composer_authority_hash(
        CustodySafeArguments.of_call("set_pipeline", initial_arguments).to_wire()
    )
    assert canonical_context.tool_arguments_hash == composer_authority_hash(
        CustodySafeArguments.of_call("set_pipeline", canonical_arguments).to_wire()
    )
    assert custody_context.tool_arguments_hash == composer_authority_hash(custody_arguments)

    assert "inline_blob" in initial_arguments["source"]
    assert INTERPRETATION_REQUIREMENTS_KEY not in initial_arguments["source"]["options"]
    assert "inline_blob" in canonical_arguments["source"]
    (source_review,) = canonical_arguments["source"]["options"][INTERPRETATION_REQUIREMENTS_KEY]
    assert source_review["id"] == "source_review:inline_source_data"
    assert source_review["user_term"] == "inline_source_data"
    assert source_review["kind"] == "invented_source"
    assert source_review["status"] == "pending"
    assert source_review["draft"] == initial_arguments["source"]["inline_blob"]["content"]
    assert source_review["event_id"] is None
    assert source_review["accepted_value"] is None
    assert source_review["accepted_artifact_hash"] is None
    assert source_review["resolved_prompt_template_hash"] is None
    expected_canonical = deepcopy(initial_arguments)
    expected_canonical["source"]["options"][INTERPRETATION_REQUIREMENTS_KEY] = deepcopy(
        canonical_arguments["source"]["options"][INTERPRETATION_REQUIREMENTS_KEY]
    )
    assert canonical_arguments == expected_canonical

    assert "inline_blob" not in custody_arguments["source"]
    blob_id = custody_arguments["source"]["blob_id"]
    assert str(UUID(blob_id)) == blob_id
    expected_custody = deepcopy(canonical_arguments)
    del expected_custody["source"]["inline_blob"]
    expected_custody["source"]["blob_id"] = blob_id
    assert custody_arguments == expected_custody
    assert (
        custody_arguments["source"]["options"][INTERPRETATION_REQUIREMENTS_KEY]
        == canonical_arguments["source"]["options"][INTERPRETATION_REQUIREMENTS_KEY]
    )
    return blob_id


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("case", "expected_code", "expected_violations", "rejected_fragment", "expected_invalid_builder_calls"),
    [
        (
            "disallowed_mime",
            "schema_validation",
            [(["source", "inline_blob", "mime_type"], "invalid_choice")],
            "application/octet-stream",
            0,
        ),
        ("unsanitizable_filename", "semantic_rule", None, "..", 1),
    ],
)
async def test_inline_candidate_argument_error_is_audited_once_and_repairable(
    tmp_path: Path,
    case: str,
    expected_code: str,
    expected_violations: list[tuple[list[str], str]] | None,
    rejected_fragment: str,
    expected_invalid_builder_calls: int,
) -> None:
    harness = _harness(tmp_path)
    state = _incremental_base_state(tmp_path)
    invalid = _inline_pipeline_args(tmp_path)
    inline_blob = invalid["source"]["inline_blob"]
    if case == "disallowed_mime":
        inline_blob["mime_type"] = rejected_fragment
    elif case == "unsanitizable_filename":
        inline_blob["filename"] = rejected_fragment
    else:  # pragma: no cover - parametrization is a closed local table
        raise AssertionError(f"unknown case: {case}")

    repaired = _inline_pipeline_args(tmp_path)
    responses = [
        _raw_tool_turn(f"call_{case}", "set_pipeline", invalid),
        _raw_tool_turn(f"call_{case}_repaired", "set_pipeline", repaired),
        _raw_fake_llm_response(content="The repaired inline proposal is pending approval."),
    ]
    invalid_turn_outcomes: list[Any] = []

    async def _llm(**_kwargs: Any) -> _FakeLLMResponse:
        if sdk.await_count == 2:
            invalid_turn_outcomes.extend(outcome_batches[0])
            assert builder.call_count == expected_invalid_builder_calls
            assert _count_rows(harness.engine, composition_proposals_table) == 0
            assert _count_rows(harness.engine, blobs_table) == 0
            assert _count_rows(harness.engine, composition_states_table) == 0
        return responses.pop(0)

    with (
        _approval_job(harness) as context,
        patch("litellm.acompletion", side_effect=_llm) as sdk,
        _record_phase3_outcomes(harness.service) as outcome_batches,
        patch(
            "elspeth.web.composer.tool_batch.build_set_pipeline_candidate",
            wraps=real_build_set_pipeline_candidate,
        ) as builder,
    ):
        result = await harness.service.compose(
            "Build a reviewed inline pipeline.",
            [],
            state,
            session_id=harness.session_id,
            user_id="proposal-prevalidation-user",
            user_message_id=harness.user_message_id,
            session_operation_context=context,
        )

    proposals = await harness.sessions.list_composition_proposals(UUID(harness.session_id))
    assert len(proposals) == 1
    assert proposals[0].tool_call_id == f"call_{case}_repaired"
    assert result.state is state
    repaired_blob_id = _assert_repaired_inline_builder_stages(builder, first_valid_call=expected_invalid_builder_calls, state=state)
    assert deep_thaw(proposals[0].arguments_json)["source"]["blob_id"] == repaired_blob_id
    with harness.engine.connect() as conn:
        assert str(conn.execute(select(blobs_table.c.id)).scalar_one()) == repaired_blob_id
    assert _count_rows(harness.engine, blobs_table) == 1
    assert _count_rows(harness.engine, composition_states_table) == 0

    arg_error_invocations = [invocation for invocation in result.tool_invocations if invocation.status is ComposerToolStatus.ARG_ERROR]
    assert len(arg_error_invocations) == 1
    arg_error_invocation = arg_error_invocations[0]
    assert arg_error_invocation.tool_call_id == f"call_{case}"
    assert arg_error_invocation.error_class == "ToolArgumentError"
    assert arg_error_invocation.version_before == state.version
    assert arg_error_invocation.version_after is None
    inline_content = invalid["source"]["inline_blob"]["content"]
    assert inline_content not in arg_error_invocation.arguments_canonical
    message_snapshots = [call.kwargs["messages"] for call in sdk.call_args_list]
    assert inline_content not in json.dumps(message_snapshots[1])

    arg_error_outcomes = [outcome for outcome in invalid_turn_outcomes if outcome.error_class == "ToolArgumentError"]
    assert len(arg_error_outcomes) == 1
    assert arg_error_outcomes[0].pre_version == state.version
    assert arg_error_outcomes[0].post_version == state.version
    assert arg_error_outcomes[0].response is None

    feedback = next(message for message in message_snapshots[1] if message.get("tool_call_id") == f"call_{case}")
    feedback_payload = json.loads(feedback["content"])
    assert feedback_payload["success"] is False
    assert feedback_payload["error_code"] == expected_code
    if expected_violations is None:
        assert "validation_errors" not in feedback_payload
        assert "'filename' must be" in feedback_payload["error"]
    else:
        assert [(entry["loc"], entry["type"]) for entry in feedback_payload["validation_errors"]] == expected_violations
    assert rejected_fragment not in feedback["content"]
    assert "caused by" not in feedback["content"]

    persisted_feedback = _persisted_tool_content(harness, f"call_{case}")
    assert json.loads(persisted_feedback)["error_class"] == "ToolArgumentError"
    assert rejected_fragment not in persisted_feedback


@pytest.mark.asyncio
@pytest.mark.parametrize("malformed_shape", ["scalar", "list", "unknown", "named"])
async def test_malformed_inline_blob_never_survives_full_compose_surfaces(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    malformed_shape: str,
) -> None:
    harness = _harness(tmp_path)
    state = _incremental_base_state(tmp_path)
    invalid = _inline_pipeline_args(tmp_path)
    private_value = f"private malformed {malformed_shape} value 71b2"
    if malformed_shape == "scalar":
        invalid["source"]["inline_blob"] = private_value
    elif malformed_shape == "list":
        invalid["source"]["inline_blob"] = [private_value, {"nested": private_value}]
    elif malformed_shape == "unknown":
        invalid["source"]["inline_blob"]["unknown"] = {"payload": private_value}
    elif malformed_shape == "named":
        invalid["sources"] = {"named": {"inline_blob": {"unknown": private_value}}}
    else:  # pragma: no cover - closed parametrization
        raise AssertionError(malformed_shape)

    repaired = _inline_pipeline_args(tmp_path)
    sent_invalid = _raw_tool_turn(f"call_malformed_{malformed_shape}", "set_pipeline", invalid)
    llm = _ScriptedProvider(
        sent_invalid,
        _raw_tool_turn(f"call_repaired_{malformed_shape}", "set_pipeline", repaired),
        _raw_fake_llm_response(content="The repaired inline proposal is pending approval."),
    )
    with _approval_job(harness) as context, patch("litellm.acompletion", new=llm.complete):
        result = await harness.service.compose(
            "Build a reviewed inline pipeline.",
            [],
            state,
            session_id=harness.session_id,
            user_id="proposal-prevalidation-user",
            user_message_id=harness.user_message_id,
            session_operation_context=context,
        )

    proposals = await harness.sessions.list_composition_proposals(UUID(harness.session_id))
    assert len(proposals) == 1
    assert private_value not in json.dumps(llm.message_snapshots)
    assert private_value not in json.dumps([deep_thaw(proposal.arguments_json) for proposal in proposals])
    assert private_value not in json.dumps([invocation.arguments_canonical for invocation in result.tool_invocations])
    assert private_value not in caplog.text
    with harness.engine.connect() as conn:
        persisted = tuple(conn.execute(select(chat_messages_table).where(chat_messages_table.c.session_id == harness.session_id)))
    public_rows = []
    private_records = []
    for row in persisted:
        envelopes = row.tool_calls or []
        if any(is_diagnostic_evidence_envelope(envelope) for envelope in envelopes):
            assert len(envelopes) == 1 and row.role == "audit" and row.writer_principal == "compose_loop"
            private_records.append(ComposerDiagnosticEvidence.from_envelope(envelopes[0], expected_session_id=harness.session_id))
        else:
            public_rows.append(row)
    assert private_value not in json.dumps([(row.content, row.raw_content, row.tool_calls) for row in public_rows])
    rejected_call_id = f"call_malformed_{malformed_shape}"
    rejected_public = [row for row in public_rows if row.role == "tool" and row.tool_call_id == rejected_call_id]
    assert len(rejected_public) == 1 and rejected_public[0].parent_assistant_id is not None
    rejected_records = [record for record in private_records if record.tool_call_id == rejected_call_id]
    assert len(rejected_records) == 1
    rejected = rejected_records[0]
    assert rejected.tool_name == "set_pipeline" and rejected.status == ComposerToolStatus.ARG_ERROR.value
    assert rejected.arguments.disposition == "filtered" and rejected.arguments.content is not None
    assert json.loads(sent_invalid.choices[0].message.tool_calls[0].function.arguments) == {"pipeline": invalid}
    expected_record = deepcopy(invalid)
    filtered = "<text filtered: unsupported at an undeclared place>"
    if malformed_shape == "scalar":
        expected_record["source"]["inline_blob"] = filtered
    elif malformed_shape == "list":
        expected_record["source"]["inline_blob"] = [filtered, {"nested": filtered}]
    elif malformed_shape == "unknown":
        expected_record["source"]["inline_blob"]["unknown"] = {"payload": filtered}
    else:
        expected_record["sources"]["named"]["inline_blob"]["unknown"] = filtered
    assert json.loads(rejected.arguments.content) == expected_record


@pytest.mark.asyncio
async def test_surrogate_inline_content_fails_closed_at_canonicalization_and_is_repairable(tmp_path: Path) -> None:
    harness = _harness(tmp_path)
    state = _incremental_base_state(tmp_path)
    invalid = _inline_pipeline_args(tmp_path)
    private_canary = "PRIVATE-SURROGATE-INLINE-CANARY"
    rejected_content = f"bad\udc80{private_canary}"
    invalid["source"]["inline_blob"]["content"] = rejected_content
    repaired = _inline_pipeline_args(tmp_path)
    responses = [
        _raw_tool_turn("call_surrogate", "set_pipeline", invalid),
        _raw_tool_turn("call_surrogate_repaired", "set_pipeline", repaired),
        _raw_fake_llm_response(content="The repaired inline proposal is pending approval."),
    ]
    invalid_turn_outcomes: list[Any] = []

    async def _llm(**_kwargs: Any) -> _FakeLLMResponse:
        if sdk.await_count == 2:
            invalid_turn_outcomes.extend(outcome_batches[0])
            assert builder.call_count == 0
            assert _count_rows(harness.engine, composition_proposals_table) == 0
            assert _count_rows(harness.engine, blobs_table) == 0
            assert _count_rows(harness.engine, composition_states_table) == 0
        return responses.pop(0)

    with (
        _approval_job(harness) as context,
        patch("litellm.acompletion", side_effect=_llm) as sdk,
        _record_phase3_outcomes(harness.service) as outcome_batches,
        patch(
            "elspeth.web.composer.tool_batch.build_set_pipeline_candidate",
            wraps=real_build_set_pipeline_candidate,
        ) as builder,
    ):
        result = await harness.service.compose(
            "Build a reviewed inline pipeline.",
            [],
            state,
            session_id=harness.session_id,
            user_id="proposal-prevalidation-user",
            user_message_id=harness.user_message_id,
            session_operation_context=context,
        )

    proposals = await harness.sessions.list_composition_proposals(UUID(harness.session_id))
    assert len(proposals) == 1
    assert proposals[0].tool_call_id == "call_surrogate_repaired"
    assert result.state is state
    repaired_blob_id = _assert_repaired_inline_builder_stages(builder, first_valid_call=0, state=state)
    assert deep_thaw(proposals[0].arguments_json)["source"]["blob_id"] == repaired_blob_id
    with harness.engine.connect() as conn:
        assert str(conn.execute(select(blobs_table.c.id)).scalar_one()) == repaired_blob_id
    assert _count_rows(harness.engine, blobs_table) == 1
    assert _count_rows(harness.engine, composition_states_table) == 0

    arg_error_invocations = [invocation for invocation in result.tool_invocations if invocation.status is ComposerToolStatus.ARG_ERROR]
    assert len(arg_error_invocations) == 1
    arg_error_invocation = arg_error_invocations[0]
    assert arg_error_invocation.tool_call_id == "call_surrogate"
    assert arg_error_invocation.error_class == "JsonBoundaryError"
    assert arg_error_invocation.version_before == state.version
    assert arg_error_invocation.version_after is None
    assert json.loads(arg_error_invocation.arguments_canonical) == {
        "_redaction_status": "invalid_tool_arguments",
        "error_class": "JsonBoundaryError",
    }
    assert private_canary not in arg_error_invocation.arguments_canonical
    message_snapshots = [call.kwargs["messages"] for call in sdk.call_args_list]
    assert private_canary not in json.dumps(message_snapshots[1])

    arg_error_outcomes = [outcome for outcome in invalid_turn_outcomes if outcome.error_class == "JsonBoundaryError"]
    assert len(arg_error_outcomes) == 1
    assert arg_error_outcomes[0].pre_version == state.version
    assert arg_error_outcomes[0].post_version == state.version
    assert arg_error_outcomes[0].response is None

    feedback = next(message for message in message_snapshots[1] if message.get("tool_call_id") == "call_surrogate")
    feedback_payload = json.loads(feedback["content"])
    assert "not valid UTF-8" in feedback_payload["error"]
    assert private_canary not in feedback["content"]

    persisted_feedback = _persisted_tool_content(harness, "call_surrogate")
    assert json.loads(persisted_feedback)["error_class"] == "JsonBoundaryError"
    assert private_canary not in persisted_feedback
    with harness.engine.connect() as conn:
        persisted_messages = tuple(
            conn.execute(
                select(chat_messages_table.c.content, chat_messages_table.c.raw_content, chat_messages_table.c.tool_calls).where(
                    chat_messages_table.c.session_id == harness.session_id
                )
            )
        )
    assert private_canary not in json.dumps(tuple(tuple(row) for row in persisted_messages))


@pytest.mark.asyncio
async def test_unexpected_candidate_finalizer_exception_uses_plugin_crash_audit_and_wrapper(tmp_path: Path) -> None:
    harness = _harness(tmp_path)
    state = _incremental_base_state(tmp_path)
    args = _inline_pipeline_args(tmp_path)
    llm = _ScriptedLLM(_tool_turn("call_finalizer_crash", "set_pipeline", args))
    unexpected = RuntimeError("candidate finalizer internal failure with private detail")

    with (
        patch.object(harness.service._provider_gateway, "_call_llm", new=llm),
        _record_phase3_outcomes(harness.service) as outcome_batches,
        patch(
            "elspeth.web.composer.tool_batch.build_set_pipeline_candidate",
            wraps=real_build_set_pipeline_candidate,
        ) as builder,
        patch("elspeth.web.composer.tool_batch.finalize_tool_result", side_effect=unexpected) as finalizer,
        pytest.raises(ComposerPluginCrashError) as exc_info,
    ):
        await harness.service.compose(
            "Build a reviewed inline pipeline.",
            [],
            state,
            session_id=harness.session_id,
            user_id="proposal-prevalidation-user",
            user_message_id=harness.user_message_id,
        )

    assert exc_info.value.original_exc is unexpected
    assert exc_info.value.__cause__ is unexpected
    assert exc_info.value.partial_state is None
    assert builder.call_count == 2
    initial_call, canonical_call = builder.call_args_list
    initial_arguments, initial_state, initial_context = initial_call.args
    canonical_arguments, canonical_state, canonical_context = canonical_call.args
    assert initial_state is canonical_state is state
    assert initial_context._interpretation_requirements_are_internal is False
    assert canonical_context._interpretation_requirements_are_internal is True
    assert INTERPRETATION_REQUIREMENTS_KEY not in initial_arguments["source"]["options"]
    (source_review,) = canonical_arguments["source"]["options"][INTERPRETATION_REQUIREMENTS_KEY]
    assert source_review["kind"] == "invented_source"
    assert source_review["status"] == "pending"
    assert finalizer.call_count == 1
    assert len(llm.message_snapshots) == 1
    assert await harness.sessions.list_composition_proposals(UUID(harness.session_id)) == []
    assert _count_rows(harness.engine, blobs_table) == 0
    assert _count_rows(harness.engine, composition_states_table) == 0

    outcomes = outcome_batches[-1]
    assert len(outcomes) == 1
    assert outcomes[0].error_class == "RuntimeError"
    assert outcomes[0].error_message == "RuntimeError"
    assert outcomes[0].pre_version == state.version
    assert outcomes[0].post_version == state.version

    assert exc_info.value.failed_turn is not None
    assert exc_info.value.failed_turn.tool_calls_attempted == 1
    persisted_feedback = _persisted_tool_content(harness, "call_finalizer_crash")
    assert json.loads(persisted_feedback) == {
        "_redaction_status": "plugin_crash",
        "error_class": "RuntimeError",
        "error_message": "<redacted-failure-message>",
    }
    assert str(unexpected) not in persisted_feedback


@pytest.mark.asyncio
async def test_preproposal_base_exception_is_audited_once_and_propagated_unchanged(tmp_path: Path) -> None:
    harness = _harness(tmp_path)
    state = _incremental_base_state(tmp_path)
    args = _inline_pipeline_args(tmp_path)
    llm = _ScriptedLLM(_tool_turn("call_finalizer_base_signal", "set_pipeline", args))
    signal = _PreproposalBaseSignal("shutdown-style private detail")
    recorded: list[Any] = []
    original_record = BufferingRecorder.record

    def _record(recorder: BufferingRecorder, invocation: Any) -> None:
        recorded.append(invocation)
        original_record(recorder, invocation)

    with (
        patch.object(harness.service._provider_gateway, "_call_llm", new=llm),
        patch(
            "elspeth.web.composer.tool_batch.build_set_pipeline_candidate",
            wraps=real_build_set_pipeline_candidate,
        ) as builder,
        patch("elspeth.web.composer.tool_batch.finalize_tool_result", side_effect=signal) as finalizer,
        patch.object(BufferingRecorder, "record", new=_record),
        pytest.raises(_PreproposalBaseSignal) as exc_info,
    ):
        await harness.service.compose(
            "Build a reviewed inline pipeline.",
            [],
            state,
            session_id=harness.session_id,
            user_id="proposal-prevalidation-user",
            user_message_id=harness.user_message_id,
        )

    assert exc_info.value is signal
    assert not isinstance(exc_info.value, ComposerPluginCrashError)
    assert builder.call_count == 2
    initial_call, canonical_call = builder.call_args_list
    initial_arguments, _initial_state, initial_context = initial_call.args
    canonical_arguments, _canonical_state, canonical_context = canonical_call.args
    assert INTERPRETATION_REQUIREMENTS_KEY not in initial_arguments["source"]["options"]
    (source_review,) = canonical_arguments["source"]["options"][INTERPRETATION_REQUIREMENTS_KEY]
    assert source_review["kind"] == "invented_source"
    assert source_review["status"] == "pending"
    assert initial_context._interpretation_requirements_are_internal is False
    assert canonical_context._interpretation_requirements_are_internal is True
    assert finalizer.call_count == 1
    assert len(llm.message_snapshots) == 1
    assert await harness.sessions.list_composition_proposals(UUID(harness.session_id)) == []
    assert _count_rows(harness.engine, blobs_table) == 0
    assert _count_rows(harness.engine, composition_states_table) == 0

    assert len(recorded) == 1
    invocation = recorded[0]
    assert invocation.tool_call_id == "call_finalizer_base_signal"
    assert invocation.status is ComposerToolStatus.PLUGIN_CRASH
    assert invocation.error_class == "_PreproposalBaseSignal"
    assert invocation.error_message == "_PreproposalBaseSignal"
    assert invocation.version_before == state.version
    assert invocation.version_after is None
    assert invocation.result_canonical is None


@pytest.mark.asyncio
async def test_candidate_prior_validation_runtime_error_uses_plugin_crash_audit_and_wrapper(tmp_path: Path) -> None:
    harness = _harness(tmp_path)
    state = _incremental_base_state(tmp_path)
    response = _tool_turn("call_prior_runtime_crash", "set_pipeline", _inline_pipeline_args(tmp_path))
    failure = RuntimeError("candidate-prior validation private detail")
    snapshot = PluginAvailabilitySnapshot.for_trained_operator(harness.catalog)
    catalog = PolicyCatalogView.for_trained_operator(harness.catalog, snapshot)
    original_validate = catalog.validate_composition_state
    armed = False
    llm_calls = 0
    recorded: list[Any] = []
    original_record = BufferingRecorder.record

    def _validate(candidate_state: CompositionState) -> Any:
        if armed:
            raise failure
        return original_validate(candidate_state)

    async def _llm(
        messages: list[dict[str, Any]],
        _tools: Any,
        *,
        provider_custody: object | None = None,
        prompt_guard_evidence: DetachedPromptGuardEvidence,
    ) -> Any:
        nonlocal armed, llm_calls
        assert messages
        llm_calls += 1
        armed = True
        return response

    def _record(recorder: BufferingRecorder, invocation: Any) -> None:
        recorded.append(invocation)
        original_record(recorder, invocation)

    with (
        patch.object(harness.service._policy_context, "build", return_value=(snapshot, catalog)),
        patch.object(harness.service._provider_gateway, "_call_llm", new=_llm),
        patch.object(catalog, "validate_composition_state", side_effect=_validate) as validation,
        patch("elspeth.web.composer.tool_batch.build_set_pipeline_candidate") as builder,
        patch("elspeth.web.composer.tool_batch.finalize_tool_result") as finalizer,
        patch.object(BufferingRecorder, "record", new=_record),
        pytest.raises(ComposerPluginCrashError) as exc_info,
    ):
        await harness.service.compose(
            "Build a reviewed inline pipeline.",
            [],
            state,
            session_id=harness.session_id,
            user_id="proposal-prevalidation-user",
            user_message_id=harness.user_message_id,
        )

    assert llm_calls == 1
    assert validation.call_count >= 1
    assert builder.call_count == 0
    assert finalizer.call_count == 0
    assert exc_info.value.original_exc is failure
    assert exc_info.value.__cause__ is failure
    assert exc_info.value.partial_state is None
    assert await harness.sessions.list_composition_proposals(UUID(harness.session_id)) == []
    assert _count_rows(harness.engine, blobs_table) == 0
    assert _count_rows(harness.engine, composition_states_table) == 0

    assert len(recorded) == 1
    invocation = recorded[0]
    assert invocation.tool_call_id == "call_prior_runtime_crash"
    assert invocation.status is ComposerToolStatus.PLUGIN_CRASH
    assert invocation.error_class == "RuntimeError"
    assert invocation.error_message == "RuntimeError"
    assert invocation.version_before == state.version
    assert invocation.version_after is None


@pytest.mark.asyncio
async def test_candidate_prior_validation_base_exception_is_audited_once_and_propagated_unchanged(tmp_path: Path) -> None:
    harness = _harness(tmp_path)
    state = _incremental_base_state(tmp_path)
    response = _tool_turn("call_prior_base_signal", "set_pipeline", _inline_pipeline_args(tmp_path))
    signal = _PreproposalBaseSignal("candidate-prior shutdown-style private detail")
    snapshot = PluginAvailabilitySnapshot.for_trained_operator(harness.catalog)
    catalog = PolicyCatalogView.for_trained_operator(harness.catalog, snapshot)
    original_validate = catalog.validate_composition_state
    armed = False
    llm_calls = 0
    recorded: list[Any] = []
    original_record = BufferingRecorder.record

    def _validate(candidate_state: CompositionState) -> Any:
        if armed:
            raise signal
        return original_validate(candidate_state)

    async def _llm(
        messages: list[dict[str, Any]],
        _tools: Any,
        *,
        provider_custody: object | None = None,
        prompt_guard_evidence: DetachedPromptGuardEvidence,
    ) -> Any:
        nonlocal armed, llm_calls
        assert messages
        llm_calls += 1
        armed = True
        return response

    def _record(recorder: BufferingRecorder, invocation: Any) -> None:
        recorded.append(invocation)
        original_record(recorder, invocation)

    with (
        patch.object(harness.service._policy_context, "build", return_value=(snapshot, catalog)),
        patch.object(harness.service._provider_gateway, "_call_llm", new=_llm),
        patch.object(catalog, "validate_composition_state", side_effect=_validate) as validation,
        patch("elspeth.web.composer.tool_batch.build_set_pipeline_candidate") as builder,
        patch("elspeth.web.composer.tool_batch.finalize_tool_result") as finalizer,
        patch.object(BufferingRecorder, "record", new=_record),
        pytest.raises(_PreproposalBaseSignal) as exc_info,
    ):
        await harness.service.compose(
            "Build a reviewed inline pipeline.",
            [],
            state,
            session_id=harness.session_id,
            user_id="proposal-prevalidation-user",
            user_message_id=harness.user_message_id,
        )

    assert llm_calls == 1
    assert validation.call_count >= 1
    assert builder.call_count == 0
    assert finalizer.call_count == 0
    assert exc_info.value is signal
    assert not isinstance(exc_info.value, ComposerPluginCrashError)
    assert await harness.sessions.list_composition_proposals(UUID(harness.session_id)) == []
    assert _count_rows(harness.engine, blobs_table) == 0
    assert _count_rows(harness.engine, composition_states_table) == 0

    assert len(recorded) == 1
    invocation = recorded[0]
    assert invocation.tool_call_id == "call_prior_base_signal"
    assert invocation.status is ComposerToolStatus.PLUGIN_CRASH
    assert invocation.error_class == "_PreproposalBaseSignal"
    assert invocation.error_message == "_PreproposalBaseSignal"
    assert invocation.version_before == state.version
    assert invocation.version_after is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("arguments", "expected_proposals", "expected_error_class"),
    [
        ({"patch": {"name": "reviewed"}}, 1, None),
        ({"patch": "not-an-object"}, 0, "ToolArgumentError"),
    ],
    ids=("valid", "invalid"),
)
async def test_incremental_explicit_approval_admits_only_valid_arguments(
    tmp_path: Path,
    arguments: dict[str, Any],
    expected_proposals: int,
    expected_error_class: str | None,
) -> None:
    harness = _harness(tmp_path)
    state = _incremental_base_state(tmp_path)
    llm = _ScriptedLLM(
        _tool_turn("call_metadata", "set_metadata", arguments),
        _fake_llm_response(content="Done."),
    )

    with (
        patch.object(harness.service._provider_gateway, "_call_llm", new=llm),
        _record_phase3_outcomes(harness.service) as outcome_batches,
        patch("elspeth.web.composer.tool_batch.build_set_pipeline_candidate") as builder,
    ):
        result = await harness.service.compose(
            "Update metadata under explicit approval.",
            [],
            state,
            session_id=harness.session_id,
            user_id="proposal-prevalidation-user",
            user_message_id=harness.user_message_id,
        )

    proposals = await harness.sessions.list_composition_proposals(UUID(harness.session_id))
    assert len(proposals) == expected_proposals
    assert builder.call_count == 0
    assert result.state is state
    outcome = outcome_batches[0][0]
    assert outcome.error_class == expected_error_class
    assert outcome.post_version == state.version


@pytest.mark.asyncio
@pytest.mark.parametrize("dialect", tuple(ToolContractDialect))
@pytest.mark.parametrize(
    ("tool_name", "arguments", "expected_success", "expected_error"),
    [
        ("set_metadata", {"patch": {}}, True, None),
        ("set_metadata", {"patch": {"name": "Untitled Pipeline"}}, True, None),
        ("set_metadata", {"patch": "invalid"}, None, "ToolArgumentError"),
        ("patch_node_options", {"node_id": "absent", "patch": {}}, False, None),
    ],
    ids=("empty-noop", "same-value-noop", "argument-error", "handler-refusal"),
)
async def test_unapplied_incremental_feedback_then_repair_stages_once(
    tmp_path: Path,
    dialect: ToolContractDialect,
    tool_name: str,
    arguments: dict[str, Any],
    expected_success: bool | None,
    expected_error: str | None,
) -> None:
    harness = _harness(tmp_path)
    harness.service._planner_dialect = dialect
    state = _incremental_base_state(tmp_path)
    repair = {"patch": {"name": "local-repair"}}
    llm = _ScriptedProvider(
        _raw_tool_turn("call_unapplied", tool_name, encode_semantic_arguments(tool_name, dialect, arguments)),
        _raw_tool_turn("call_repair", "set_metadata", encode_semantic_arguments("set_metadata", dialect, repair)),
        _raw_fake_llm_response(content="The repair awaits approval."),
    )
    progress = []

    async def record_progress(event: Any) -> None:
        progress.append(event)

    with (
        patch("litellm.acompletion", new=llm.complete),
        _record_phase3_outcomes(harness.service) as batches,
        patch("elspeth.web.composer.tool_batch.execute_tool", wraps=real_execute_tool) as execution,
    ):
        result = await harness.service.compose(
            "Update the metadata.",
            [],
            state,
            session_id=harness.session_id,
            user_id="proposal-prevalidation-user",
            user_message_id=harness.user_message_id,
            progress=record_progress,
        )
    proposals = await harness.sessions.list_composition_proposals(UUID(harness.session_id))
    assert [proposal.tool_call_id for proposal in proposals] == ["call_repair"]
    assert result.state is state
    assert len(result.tool_invocations) == 2
    # The declared schema refuses malformed arguments before the tool executes.
    assert execution.call_count == (1 if expected_error else 2)
    assert len(batches[0]) == 1
    outcome = batches[0][0]
    assert outcome.post_version == state.version
    assert outcome.error_class == expected_error
    feedback = [m for m in llm.message_snapshots[1] if m.get("role") == "tool" and m["tool_call_id"] == "call_unapplied"]
    assert len(feedback) == 1
    payload = json.loads(feedback[0]["content"])
    if expected_success is not None:
        assert payload["success"] is expected_success
        assert payload["version"] == state.version
        assert payload["affected_nodes"] == []
        assert "validation_delta" not in payload
        assert "applied_component" not in payload
        assert "PREVALIDATION_REJECTED" not in feedback[0]["content"]
    else:
        assert payload["success"] is False
        assert payload["error_code"] == "schema_validation"
        assert [(entry["loc"], entry["type"]) for entry in payload["validation_errors"]] == [(["patch"], "invalid_type")]
    if expected_success:
        assert payload["validation"]["is_valid"] is False
        assert payload["validation"]["errors"]
        assert any("unchanged" in event.headline.lower() for event in progress)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "call_kind", ("blob-refusal", "blob-argument", "at-cap-noop", "at-cap-refusal", "at-cap-blob-refusal", "change", "inline")
)
async def test_proposal_cap_counts_only_admitted_changes(tmp_path: Path, call_kind: str) -> None:
    """The per-turn cap counts published proposals only.

    Explicit approval refuses a response carrying more than one
    composition-changing mutation before publication, so the ten admitted
    proposals are blob deletions and at most one composition call rides in the
    tail. The eleven-call non-admitted cases are blob calls for the same reason.
    """
    from tests.helpers.session_fences import fenced_operation_context

    harness = _harness(tmp_path)
    state = _incremental_base_state(tmp_path)
    at_cap = call_kind.startswith("at-cap") or call_kind in {"change", "inline"}
    calls = []
    for i in range(10 if at_cap else 0):
        with fenced_operation_context(harness.engine, harness.session_id, operation_kind=SessionOperationKind.CREATE) as operation:
            blob = await BlobServiceImpl(harness.engine, tmp_path).create_blob(
                UUID(harness.session_id),
                f"retained-{i}.txt",
                b"original",
                "text/plain",
                created_by="assistant",
                session_operation_context=operation,
                origin=UserRequest(),
            )
        calls.append({"id": f"call_change_{i}", "name": "delete_blob", "arguments": {"blob_id": str(blob.id)}})
    seeded_blobs = len(calls)
    tool_name, arguments = (
        ("patch_node_options", {"node_id": "absent", "patch": {}}) if call_kind == "at-cap-refusal" else ("set_metadata", {"patch": {}})
    )
    if call_kind == "change":
        tool_name, arguments = "set_metadata", {"patch": {"name": "excess"}}
    if call_kind == "blob-argument":
        tool_name, arguments = "delete_blob", {"blob_id": 7}
    if call_kind == "inline":
        tool_name, arguments = "set_pipeline", _inline_pipeline_args(tmp_path)
    if call_kind in {"blob-refusal", "at-cap-blob-refusal"}:
        tool_name, arguments = "delete_blob", {"blob_id": str(uuid4())}
    calls.extend({"id": f"call_tail_{i}", "name": tool_name, "arguments": arguments} for i in range(1 if at_cap else 11))
    llm = _ScriptedLLM(_fake_llm_response(tool_calls=tuple(calls)), _fake_llm_response(content="Done."))
    with patch.object(harness.service._provider_gateway, "_call_llm", new=llm):
        if call_kind in {"change", "inline"}:
            with pytest.raises(ComposerConvergenceError) as raised:
                await harness.service.compose(
                    "Review these edits.",
                    [],
                    state,
                    session_id=harness.session_id,
                    user_id="proposal-prevalidation-user",
                    user_message_id=harness.user_message_id,
                )
            assert raised.value.evidence == ToolCallCapEvidence(observed=11, cap=10, cap_kind="pending_proposals")
            assert len(raised.value.tool_invocations) == 10
        else:
            result = await harness.service.compose(
                "Review these edits.",
                [],
                state,
                session_id=harness.session_id,
                user_id="proposal-prevalidation-user",
                user_message_id=harness.user_message_id,
            )
            assert len(result.tool_invocations) == len(calls)
            assert result.state is state
    proposals = await harness.sessions.list_composition_proposals(UUID(harness.session_id))
    assert len(proposals) == (10 if at_cap else 0)
    assert {proposal.tool_name for proposal in proposals} == ({"delete_blob"} if at_cap else set())
    assert _count_rows(harness.engine, blobs_table) == seeded_blobs


@pytest.mark.asyncio
@pytest.mark.parametrize("named_sources", (False, True), ids=("singleton-source", "named-source"))
@pytest.mark.parametrize("trust_mode", ("explicit_approve", "auto_commit"))
async def test_identical_canonical_candidate_returns_unchanged_without_proposal(
    tmp_path: Path, named_sources: bool, trust_mode: str
) -> None:
    harness = _harness(tmp_path)
    await harness.sessions.update_composer_preferences(
        UUID(harness.session_id), trust_mode=trust_mode, density_default="high", actor="user:proposal-prevalidation-user"
    )
    arguments = _valid_pipeline_args(tmp_path)
    sources = {"orders" if named_sources else "source": arguments["source"]}
    if named_sources:
        del arguments["source"]
        arguments["sources"] = sources
    state = _stored_pipeline_state(arguments, sources=sources, version=7)
    llm = _ScriptedLLM(
        _tool_turn("call_identical", "set_pipeline", arguments),
        _fake_llm_response(content="The pipeline is unchanged."),
    )
    progress_events = []

    async def record_progress(event: Any) -> None:
        progress_events.append(event)

    with (
        patch.object(harness.service._provider_gateway, "_call_llm", new=llm),
        patch("elspeth.web.composer.tool_batch.execute_tool", wraps=real_execute_tool) as executor,
        patch.object(AntiAnchorTracker, "record_failure", autospec=True) as record_failure,
        patch.object(AntiAnchorTracker, "record_success", autospec=True) as record_success,
        _record_phase3_outcomes(harness.service) as batches,
    ):
        result = await harness.service.compose(
            "Keep the current pipeline.",
            [],
            state,
            session_id=harness.session_id,
            user_id="proposal-prevalidation-user",
            user_message_id=harness.user_message_id,
            progress=record_progress,
        )
    assert await harness.sessions.list_composition_proposals(UUID(harness.session_id)) == []
    assert result.state is state
    assert result.state.version == 7
    assert len(llm.message_snapshots) == 2
    executor.assert_not_called()
    record_failure.assert_not_called()
    record_success.assert_not_called()
    (invocation,) = result.tool_invocations
    assert invocation.arguments_canonical == canonical_json(arguments)
    assert invocation.arguments_hash == stable_hash(arguments)
    assert invocation.authority_arguments_hash == composer_authority_hash(arguments)
    outcome = batches[0][0]
    assert outcome.response.success is True
    assert outcome.response.updated_state is state
    assert outcome.response.affected_nodes == ()
    assert outcome.response.prior_validation is None
    assert "validation_delta" not in outcome.response.to_dict()
    assert any("unchanged" in event.headline for event in progress_events)
    assert not any("has updated the pipeline" in event.headline for event in progress_events)
    assert json.loads(_persisted_tool_content(harness, "call_identical"))["version"] == 7
    feedback = next(message for message in llm.message_snapshots[1] if message.get("tool_call_id") == "call_identical")
    assert json.loads(feedback["content"])["draft_changes"] == []
    assert "PREVALIDATION_REJECTED" not in canonical_json(outcome.response.to_dict())
    assert _count_rows(harness.engine, blobs_table) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("trust_mode", ("explicit_approve", "auto_commit"))
async def test_each_replacement_of_one_batch_is_applied_from_its_own_candidate(tmp_path: Path, trust_mode: str) -> None:
    """Approval mode refuses the batch as a whole, so only auto-commit holds two candidates."""
    harness = _harness(tmp_path)
    await harness.sessions.update_composer_preferences(
        UUID(harness.session_id), trust_mode=trust_mode, density_default="high", actor="user:proposal-prevalidation-user"
    )
    llm = _ScriptedLLM(
        _fake_llm_response(
            tool_calls=tuple(
                {"id": f"call_{name}", "name": "set_pipeline", "arguments": _valid_pipeline_args(tmp_path, metadata_name=name)}
                for name in ("first", "second")
            )
        )
    )
    with patch.object(harness.service._provider_gateway, "_call_llm", new=llm), _record_phase3_outcomes(harness.service) as batches:
        result = await harness.service.compose(
            "Write the values to a file.",
            [],
            _incremental_base_state(tmp_path),
            session_id=harness.session_id,
            user_id="proposal-prevalidation-user",
            user_message_id=harness.user_message_id,
        )
    responses = [outcome.response for outcome in batches[0]]
    stored = [json.loads(_persisted_tool_content(harness, call_id)) for call_id in ("call_first", "call_second")]
    assert await harness.sessions.list_composition_proposals(UUID(harness.session_id)) == []
    if trust_mode == "explicit_approve":
        assert [[error.error_code for error in response.validation.errors] for response in responses] == [["approval_batch_not_atomic"]] * 2
        assert [content["version"] for content in stored] == [1, 1]
        return
    assert [(response.success, response.updated_state.metadata.name) for response in responses] == [(True, "first"), (True, "second")]
    assert [content["version"] for content in stored] == [2, 3]
    assert result.state is responses[1].updated_state


@pytest.mark.asyncio
async def test_auto_equal_shaped_candidate_with_profile_objection_retains_validation_precedence(tmp_path: Path) -> None:
    harness = _harness(tmp_path)
    await harness.sessions.update_composer_preferences(
        UUID(harness.session_id),
        trust_mode="auto_commit",
        density_default="high",
        actor="user:proposal-prevalidation-user",
    )
    arguments = _valid_pipeline_args(tmp_path, metadata_name="final-profile-reject")
    state = _stored_pipeline_state(arguments, sources={"source": arguments["source"]}, version=7)
    snapshot = PluginAvailabilitySnapshot.for_trained_operator(harness.catalog)
    catalog = _FinalRejectingCatalog.for_trained_operator(harness.catalog, snapshot)
    llm = _ScriptedLLM(
        _tool_turn("call_profile_equal", "set_pipeline", arguments), _fake_llm_response(content="Current policy still objects.")
    )
    with (
        patch.object(harness.service._policy_context, "build", return_value=(snapshot, catalog)),
        patch.object(harness.service._provider_gateway, "_call_llm", new=llm),
        patch("elspeth.web.composer.tool_batch.execute_tool", wraps=real_execute_tool) as executor,
        _record_phase3_outcomes(harness.service) as batches,
    ):
        result = await harness.service.compose(
            "Keep this pipeline.",
            [],
            state,
            session_id=harness.session_id,
            user_id="proposal-prevalidation-user",
            user_message_id=harness.user_message_id,
        )
    executor.assert_called_once()
    assert len(result.tool_invocations) == 1
    response = batches[0][0].response
    assert response.success
    assert not response.validation.is_valid
    assert any(entry.error_code == "profile_complete_state_rejected" for entry in response.validation.errors)
    assert not any("unchanged" in hint.text for hint in response.post_call_hints)
    assert await harness.sessions.list_composition_proposals(UUID(harness.session_id)) == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("family", "changed", "patch_kind"),
    [(family, changed, "empty") for family in ("metadata", "source", "node", "output", "edge", "replacement") for changed in (False, True)]
    + [(family, False, patch_kind) for family in ("source", "node", "output") for patch_kind in ("same-value", "absent-null")],
)
async def test_semantic_admission_across_incremental_mutation_families(
    tmp_path: Path,
    family: str,
    changed: bool,
    patch_kind: str,
) -> None:
    harness = _harness(tmp_path)
    pipeline = _valid_pipeline_args(tmp_path)
    pipeline["source"]["on_success"] = "rows"
    pipeline["nodes"] = [
        {
            "id": "map",
            "node_type": "transform",
            "plugin": "field_mapper",
            "input": "rows",
            "on_success": "main",
            "on_error": "discard",
            "options": {"schema": {"mode": "observed"}, "mapping": {}},
        }
    ]
    pipeline["edges"] = [{"id": "incoming", "from_node": "source", "to_node": "map", "edge_type": "on_success", "label": None}]
    state = _stored_pipeline_state(pipeline, sources={"source": pipeline["source"]}, version=7)
    cases = {
        "metadata": ("set_metadata", {"patch": {"name": "changed" if changed else "proposal-valid"}}),
        "source": ("patch_source_options", {"patch": {"csv_options": {"delimiter": ";"}} if changed else {}}),
        "node": ("patch_node_options", {"node_id": "map", "patch": {"select_only": True} if changed else {}}),
        "output": ("patch_output_options", {"sink_name": "main", "patch": {"format": "json"} if changed else {}}),
        "edge": ("upsert_edge", {**pipeline["edges"][0], "label": "changed" if changed else None}),
        "replacement": ("set_pipeline", {**pipeline, "metadata": {"name": "changed" if changed else "proposal-valid"}}),
    }
    tool_name, arguments = cases[family]
    if patch_kind == "same-value":
        arguments["patch"] = {"source": {"schema": {"mode": "observed"}}, "node": {"mapping": {}}, "output": {"format": "jsonl"}}[family]
    elif patch_kind == "absent-null":
        arguments["patch"] = {"not_present": None}
    llm = _ScriptedLLM(_tool_turn("call_family", tool_name, arguments), _fake_llm_response(content="Done."))
    with (
        patch.object(harness.service._provider_gateway, "_call_llm", new=llm),
        _record_phase3_outcomes(harness.service) as batches,
    ):
        result = await harness.service.compose(
            "Review this pipeline edit.",
            [],
            state,
            session_id=harness.session_id,
            user_id="proposal-prevalidation-user",
            user_message_id=harness.user_message_id,
        )
    proposals = await harness.sessions.list_composition_proposals(UUID(harness.session_id))
    assert len(proposals) == int(changed)
    assert result.state is state
    assert len(result.tool_invocations) == 1
    outcome = batches[0][0]
    assert outcome.error_class is None
    assert outcome.response.success is True
    assert outcome.post_version == state.version
    if not changed:
        payload = outcome.response.to_dict()
        assert payload["affected_nodes"] == []
        assert "validation_delta" not in payload
        assert "applied_component" not in payload
        assert any("unchanged" in hint["text"] for hint in payload["post_call_hints"])


@pytest.mark.asyncio
async def test_noop_between_failures_neither_clears_nor_increments_anti_anchor(tmp_path: Path) -> None:
    harness = _harness(tmp_path)
    state = _incremental_base_state(tmp_path)
    refusal = {"node_id": "absent", "patch": {}}
    llm = _ScriptedProvider(
        _raw_tool_turn("call_failure_1", "patch_node_options", refusal),
        _raw_tool_turn("call_noop", "set_metadata", {"patch": {}}),
        _raw_tool_turn("call_failure_2", "patch_node_options", refusal),
        _raw_tool_turn("call_failure_3", "patch_node_options", refusal),
        _raw_fake_llm_response(content="A target must be configured."),
    )
    with patch("litellm.acompletion", new=llm.complete):
        result = await harness.service.compose(
            "Update an existing node.",
            [],
            state,
            session_id=harness.session_id,
            user_id="proposal-prevalidation-user",
            user_message_id=harness.user_message_id,
        )
    assert await harness.sessions.list_composition_proposals(UUID(harness.session_id)) == []
    assert len(result.tool_invocations) == 4
    hints = [
        message for message in llm.message_snapshots[-1] if message.get("role") == "user" and "[ELSPETH-SYSTEM-HINT]" in message["content"]
    ]
    assert len(hints) == 1
    assert "last 3 calls to `patch_node_options`" in hints[0]["content"]


@pytest.mark.asyncio
@pytest.mark.parametrize("changed", (False, True), ids=("version-incrementing-noop", "change"))
async def test_immediate_auto_metadata_retains_existing_version_behavior(tmp_path: Path, changed: bool) -> None:
    harness = _harness(tmp_path)
    await harness.sessions.update_composer_preferences(
        UUID(harness.session_id),
        trust_mode="auto_commit",
        density_default="high",
        actor="user:proposal-prevalidation-user",
    )
    state = _incremental_base_state(tmp_path)
    llm = _ScriptedLLM(
        _tool_turn("call_auto_metadata", "set_metadata", {"patch": {"name": "changed"} if changed else {}}),
        _fake_llm_response(content="Done."),
    )
    with patch.object(harness.service._provider_gateway, "_call_llm", new=llm):
        result = await harness.service.compose(
            "Update metadata.",
            [],
            state,
            session_id=harness.session_id,
            user_id="proposal-prevalidation-user",
            user_message_id=harness.user_message_id,
        )
    assert result.state.version == state.version + 1
    assert result.state.metadata.name == ("changed" if changed else state.metadata.name)
    assert await harness.sessions.list_composition_proposals(UUID(harness.session_id)) == []


class _AdmissionSecretInventory:
    def list_refs(self, user_id: str) -> list[SecretInventoryItem]:
        assert user_id == "proposal-prevalidation-user"
        return [SecretInventoryItem(name="PIPELINE_API_KEY", scope="user", available=True, source_kind="stored")]

    def has_ref(self, user_id: str, name: str) -> bool:
        assert user_id == "proposal-prevalidation-user"
        return name == "PIPELINE_API_KEY"

    def resolve(self, user_id: str, name: str) -> ResolvedSecret | None:
        raise AssertionError("Admission must never resolve secret values")


@pytest.mark.asyncio
@pytest.mark.parametrize("policy_match", (True, False), ids=("exact-allowlist", "near-match-denied"))
@pytest.mark.parametrize("already_wired", (False, True), ids=("unwired", "same-marker"))
async def test_secret_marker_admission_uses_policy_once_without_resolving_values(
    tmp_path: Path,
    policy_match: bool,
    already_wired: bool,
) -> None:
    from elspeth.web.composer.tools import secrets

    rules = (
        SecretWiringRuleSettings(
            secret="PIPELINE_API_KEY",
            component_type="source",
            plugin="azure_blob",
            option_key="sas_token",
            origin="https://tools.blob.core.windows.net" if policy_match else "https://tools-near-match.blob.core.windows.net",
        ),
    )
    harness = _harness(tmp_path, secret_service=_AdmissionSecretInventory(), secret_rules=rules)
    state = _incremental_base_state(tmp_path)
    options: dict[str, Any] = {"account_url": "https://tools.blob.core.windows.net", "schema": {"mode": "observed"}}
    if already_wired:
        options["sas_token"] = {"secret_ref": "PIPELINE_API_KEY"}
    state = state.with_source(replace(state.sources["source"], plugin="azure_blob", options=options))
    llm = _ScriptedLLM(
        _tool_turn(
            "call_secret",
            "wire_secret_ref",
            {"name": "PIPELINE_API_KEY", "target": "source", "option_key": "sas_token"},
        ),
        _fake_llm_response(content="Done."),
    )
    with (
        patch.object(harness.service._provider_gateway, "_call_llm", new=llm),
        patch.object(secrets, "_reconciled_secret_wire_result", wraps=secrets._reconciled_secret_wire_result) as reconciliation,
        _record_phase3_outcomes(harness.service) as batches,
    ):
        result = await harness.service.compose(
            "Use the available secret reference.",
            [],
            state,
            session_id=harness.session_id,
            user_id="proposal-prevalidation-user",
            user_message_id=harness.user_message_id,
        )
    proposals = await harness.sessions.list_composition_proposals(UUID(harness.session_id))
    assert len(proposals) == int(policy_match and not already_wired)
    assert result.state is state
    assert len(result.tool_invocations) == 1
    assert reconciliation.call_count == int(policy_match)
    assert batches[0][0].response.success is policy_match
    if not policy_match:
        assert any(entry.error_code == "unauthorized_secret_ref" for entry in batches[0][0].response.validation.errors)


@pytest.mark.asyncio
@pytest.mark.parametrize("blob_kind", ("user", "same-marker", "not-ready", "missing", "llm"))
async def test_blob_marker_admission_checks_real_metadata_and_modality(tmp_path: Path, blob_kind: str) -> None:
    from elspeth.web.composer.tools import blobs
    from tests.helpers.session_fences import fenced_operation_context
    from tests.unit.web.composer.test_blob_inline_tools import _inline_ref_state

    harness = _harness(tmp_path)
    state = _inline_ref_state()
    blob_id = uuid4()
    if blob_kind in {"user", "same-marker", "not-ready"}:
        with fenced_operation_context(harness.engine, harness.session_id, operation_kind=SessionOperationKind.CREATE) as operation:
            blob = await BlobServiceImpl(harness.engine, tmp_path).create_blob(
                UUID(harness.session_id),
                "prompt.txt",
                b"A user supplied prompt",
                "text/plain",
                session_operation_context=operation,
                origin=UserRequest(),
            )
        blob_id = blob.id
        if blob_kind == "not-ready":
            from tests.unit.web.composer.test_blob_inline_tools import _mark_blob_pending

            _mark_blob_pending({"engine": harness.engine}, str(blob_id))
    elif blob_kind == "llm":
        snapshot = PluginAvailabilitySnapshot.for_trained_operator(harness.catalog)
        view = PolicyCatalogView.for_trained_operator(harness.catalog, snapshot)
        with fenced_operation_context(harness.engine, harness.session_id, operation_kind=SessionOperationKind.COMPOSE) as operation:
            created = real_execute_tool(
                "create_blob",
                {"filename": "prompt.txt", "mime_type": "text/plain", "content": "Generated prompt content"},
                state,
                view,
                plugin_snapshot=snapshot,
                data_dir=str(tmp_path),
                session_engine=harness.engine,
                session_id=harness.session_id,
                effect_origin=effect_binder(harness.engine, operation, "create_blob", harness.user_message_id),
                session_operation_context=operation,
                session_operation_authority=harness.sessions.session_operation_authority,
                user_message_id=harness.user_message_id,
                user_message_content="Generate a prompt.",
                composer_model_identifier="test-model",
                composer_model_version="test-v1",
                composer_provider="test",
                composer_skill_hash="a" * 64,
                tool_arguments_hash="b" * 64,
            )
        assert created.success is True
        blob_id = UUID(created.data["blob_id"])
        with harness.engine.connect() as conn:
            assert (
                conn.execute(select(blobs_table.c.creation_modality).where(blobs_table.c.id == str(blob_id))).scalar_one()
                == "llm_generated"
            )
    if blob_kind == "same-marker":
        snapshot = PluginAvailabilitySnapshot.for_trained_operator(harness.catalog)
        view = PolicyCatalogView.for_trained_operator(harness.catalog, snapshot)
        wired = real_execute_tool(
            "wire_blob_inline_ref",
            {"field_path": "node:classify.options.prompt_template", "blob_id": str(blob_id)},
            state,
            view,
            plugin_snapshot=snapshot,
            session_engine=harness.engine,
            session_id=harness.session_id,
        )
        assert wired.success is True
        state = wired.updated_state
    llm = _ScriptedLLM(
        _tool_turn(
            "call_blob_marker", "wire_blob_inline_ref", {"field_path": "node:classify.options.prompt_template", "blob_id": str(blob_id)}
        ),
        _fake_llm_response(content="Done."),
    )
    with (
        patch.object(harness.service._provider_gateway, "_call_llm", new=llm),
        patch.object(blobs, "_sync_get_blob", wraps=blobs._sync_get_blob) as metadata_lookup,
        _record_phase3_outcomes(harness.service) as batches,
    ):
        result = await harness.service.compose(
            "Use the supplied prompt artifact.",
            [],
            state,
            session_id=harness.session_id,
            user_id="proposal-prevalidation-user",
            user_message_id=harness.user_message_id,
        )
    assert result.state is state
    assert len(result.tool_invocations) == 1
    proposals = await harness.sessions.list_composition_proposals(UUID(harness.session_id))
    # LLM-authored scalar prompt files now enter the same pending full-content
    # review path as uploaded files; metadata and modality are still checked.
    assert len(proposals) == int(blob_kind in {"user", "llm"})
    assert metadata_lookup.call_count == 1
    assert batches[0][0].response.success is (blob_kind in {"user", "same-marker", "llm"})
    assert _count_rows(harness.engine, blobs_table) == int(blob_kind != "missing")


@pytest.mark.asyncio
async def test_successful_noop_preserves_standing_invalid_validation_and_preflight(tmp_path: Path) -> None:
    harness = _harness(tmp_path)
    state = _incremental_base_state(tmp_path)
    llm = _ScriptedLLM(
        _tool_turn("call_preview", "preview_pipeline", {}),
        _tool_turn("call_noop", "set_metadata", {"patch": {}}),
        _fake_llm_response(content="The current draft still needs an output."),
    )
    dispatches = []
    dispatch = harness.service._dispatch_tool_batch

    async def record_dispatch(**kwargs: Any) -> Any:
        dispatched = await dispatch(**kwargs)
        dispatches.append(dispatched[0])
        return dispatched

    with (
        patch.object(harness.service._provider_gateway, "_call_llm", new=llm),
        patch.object(harness.service, "_dispatch_tool_batch", new=record_dispatch),
    ):
        result = await harness.service.compose(
            "Inspect the draft and keep its metadata.",
            [],
            state,
            session_id=harness.session_id,
            user_id="proposal-prevalidation-user",
            user_message_id=harness.user_message_id,
        )
    assert len(dispatches) == 2
    preview, noop = dispatches
    assert preview.last_validation.is_valid is False
    assert preview.last_runtime_preflight is not None
    assert noop.last_validation is preview.last_validation
    assert noop.last_runtime_preflight is preview.last_runtime_preflight
    assert noop.state is state
    assert noop.mutation_success_observed is False
    response = noop.tool_outcomes[0].response
    assert response.success is True
    assert response.validation is preview.last_validation
    assert response.runtime_preflight is preview.last_runtime_preflight
    assert response.to_dict()["affected_nodes"] == []
    assert "validation_delta" not in response.to_dict()
    assert result.state is state
    assert await harness.sessions.list_composition_proposals(UUID(harness.session_id)) == []


@pytest.mark.asyncio
async def test_equal_incremental_edit_does_not_stage_a_proposal_for_standing_control_gaps(tmp_path: Path) -> None:
    from tests.helpers.tool_calls import execute_tool
    from tests.integration.web.composer.test_freeform_required_controls import _incremental_textract_state, _required_textract_policy

    harness = _harness(tmp_path)
    view, snapshot = _required_textract_policy(tmp_path)
    incomplete, output = await _incremental_textract_state(tmp_path, harness=harness, view=view, snapshot=snapshot)
    completed = execute_tool(
        "set_output",
        output,
        incomplete,
        view,
        plugin_snapshot=snapshot,
        data_dir=str(tmp_path),
        session_engine=harness.engine,
        session_id=harness.session_id,
        user_id="proposal-prevalidation-user",
        validate_arguments=True,
        require_data_dir_for_paths=True,
        raise_schema_argument_errors=True,
    )
    assert completed.success is True
    assert completed.validation.is_valid is True
    state = completed.updated_state
    assert not any(node.plugin.startswith("aws_bedrock_") for node in state.nodes)
    llm = _ScriptedLLM(
        _tool_turn("call_controls", "set_metadata", {"patch": {}}),
        _fake_llm_response(content="The metadata is unchanged."),
    )
    with (
        patch.object(harness.service._policy_context, "build", return_value=(snapshot, view)),
        patch.object(harness.service._provider_gateway, "_call_llm", new=llm),
    ):
        result = await harness.service.compose(
            "Keep the current metadata.",
            [],
            state,
            session_id=harness.session_id,
            user_id="proposal-prevalidation-user",
            user_message_id=harness.user_message_id,
        )
    assert result.state is state
    assert await harness.sessions.list_composition_proposals(UUID(harness.session_id)) == []
    assert {node.id for node in result.state.nodes} == {node.id for node in state.nodes}


@pytest.mark.asyncio
async def test_canonical_source_order_change_remains_stageable(tmp_path: Path) -> None:
    harness = _harness(tmp_path)
    arguments = _valid_pipeline_args(tmp_path)
    source = arguments.pop("source")
    arguments["sources"] = {"orders": source, "refunds": {**source, "on_success": "refunds_out"}}
    arguments["outputs"].append(
        {
            **arguments["outputs"][0],
            "sink_name": "refunds_out",
            "options": {**arguments["outputs"][0]["options"], "path": str(tmp_path / "outputs" / harness.session_id / "refunds.jsonl")},
        }
    )
    state = _stored_pipeline_state(arguments, sources=arguments["sources"], version=4)
    arguments["sources"] = dict(reversed(tuple(arguments["sources"].items())))
    llm = _ScriptedLLM(_tool_turn("call_reorder", "set_pipeline", arguments), _fake_llm_response(content="Order change awaits approval."))
    with patch.object(harness.service._provider_gateway, "_call_llm", new=llm):
        result = await harness.service.compose(
            "Change the source order.",
            [],
            state,
            session_id=harness.session_id,
            user_id="proposal-prevalidation-user",
            user_message_id=harness.user_message_id,
        )
    assert result.state is state
    proposals = await harness.sessions.list_composition_proposals(UUID(harness.session_id))
    assert len(proposals) == 1
    assert tuple(proposals[0].arguments_json["sources"]) == ("refunds", "orders")


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name", ("update_blob", "delete_blob"))
@pytest.mark.parametrize("content", ("replacement bytes", "original bytes"))
@pytest.mark.parametrize("spelling", UUID_SPELLINGS)
@pytest.mark.parametrize("dialect", tuple(ToolContractDialect))
async def test_durable_blob_mutations_admit_and_stage_without_executing_effect_handler(
    tmp_path: Path, tool_name: str, content: str, spelling: str, dialect: ToolContractDialect
) -> None:
    from tests.helpers.session_fences import fenced_operation_context

    harness = _harness(tmp_path)
    harness.service._planner_dialect = dialect
    state = _incremental_base_state(tmp_path)
    with fenced_operation_context(harness.engine, harness.session_id, operation_kind=SessionOperationKind.CREATE) as operation:
        blob = await BlobServiceImpl(harness.engine, tmp_path).create_blob(
            UUID(harness.session_id),
            "retained.txt",
            b"original bytes",
            "text/plain",
            created_by="assistant",
            session_operation_context=operation,
            origin=UserRequest(),
        )
    arguments = {"blob_id": uuid_spelling(str(blob.id), spelling)}
    if tool_name == "update_blob":
        arguments["content"] = content
    llm = _ScriptedProvider(
        _raw_tool_turn("call_durable", tool_name, encode_semantic_arguments(tool_name, dialect, arguments)),
        _raw_fake_llm_response(content="The blob change awaits approval."),
    )
    with (
        patch("litellm.acompletion", new=llm.complete),
        patch("elspeth.web.composer.tool_batch.execute_tool", side_effect=AssertionError("Durable tool must never be previewed")),
    ):
        result = await harness.service.compose(
            "Review this blob change.",
            [],
            state,
            session_id=harness.session_id,
            user_id="proposal-prevalidation-user",
            user_message_id=harness.user_message_id,
        )
    assert result.state is state
    assert len(result.tool_invocations) == 1
    assert Path(blob.storage_path).read_bytes() == b"original bytes"
    proposals = await harness.sessions.list_composition_proposals(UUID(harness.session_id))
    assert [proposal.tool_name for proposal in proposals] == [tool_name]
    assert proposals[0].arguments_json == arguments
    assert proposals[0].tool_arguments_hash == stable_hash(arguments)
    assert json.loads(result.tool_invocations[0].arguments_canonical)["blob_id"] == arguments["blob_id"]
    captured = next(message for message in llm.message_snapshots[1] if message["role"] == "assistant" and message.get("tool_calls"))
    assert json.loads(captured["tool_calls"][0]["function"]["arguments"])["blob_id"] == arguments["blob_id"]
    assert _count_rows(harness.engine, blobs_table) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tool_name,refusal",
    [(tool, refusal) for tool in ("update_blob", "delete_blob") for refusal in ("nonready", "bound", "missing")]
    + [("update_blob", "quota")],
)
@pytest.mark.parametrize("spelling", ["canonical", "braced", "urn"])
@pytest.mark.parametrize("dialect", tuple(ToolContractDialect))
async def test_blob_admission_refuses_known_ineligible_effect_once_without_proposal(
    tmp_path: Path, tool_name: str, refusal: str, spelling: str, dialect: ToolContractDialect
) -> None:
    from sqlalchemy import update

    from tests.helpers.session_fences import fenced_operation_context

    harness = _harness(tmp_path)
    harness.service._planner_dialect = dialect
    state = _incremental_base_state(tmp_path)
    with fenced_operation_context(harness.engine, harness.session_id, operation_kind=SessionOperationKind.CREATE) as operation:
        blob = await BlobServiceImpl(harness.engine, tmp_path).create_blob(
            UUID(harness.session_id),
            "retained.txt",
            b"original bytes",
            "text/plain",
            created_by="assistant",
            session_operation_context=operation,
            origin=UserRequest(),
        )
    if refusal == "nonready":
        with harness.engine.begin() as connection:
            connection.execute(update(blobs_table).where(blobs_table.c.id == str(blob.id)).values(status="pending"))
    elif refusal == "bound":
        state = replace(
            state,
            sources={
                name: replace(source, options={**source.options, "path": "elsewhere.txt", "blob_ref": str(blob.id)})
                for name, source in state.sources.items()
            },
        )
    elif refusal == "quota":
        harness.service._settings = harness.service._settings.model_copy(update={"max_blob_storage_per_session_bytes": 15})
    arguments = {"blob_id": uuid_spelling(str(uuid4()) if refusal == "missing" else str(blob.id), spelling)}
    if tool_name == "update_blob":
        arguments["content"] = "replacement bytes"
    llm = _ScriptedProvider(
        _raw_tool_turn("call_refused_blob", tool_name, encode_semantic_arguments(tool_name, dialect, arguments)),
        _raw_tool_turn(
            "call_repair", "set_metadata", encode_semantic_arguments("set_metadata", dialect, {"patch": {"name": "repaired draft"}})
        ),
        _raw_fake_llm_response(content="The repair awaits approval."),
    )
    with patch("litellm.acompletion", new=llm.complete), _record_phase3_outcomes(harness.service) as batches:
        result = await harness.service.compose(
            "Review this blob change.",
            [],
            state,
            session_id=harness.session_id,
            user_id="proposal-prevalidation-user",
            user_message_id=harness.user_message_id,
        )
    proposals = await harness.sessions.list_composition_proposals(UUID(harness.session_id))
    assert [proposal.tool_call_id for proposal in proposals] == ["call_repair"]
    feedback = [message for message in llm.message_snapshots[1] if message.get("tool_call_id") == "call_refused_blob"]
    assert len(feedback) == 1
    assert json.loads(feedback[0]["content"])["success"] is False
    if refusal == "bound":
        assert "current composition" in feedback[0]["content"]
    outcomes = [outcome for batch in batches for outcome in batch if outcome.call.function.name == tool_name]
    assert len(outcomes) == 1
    assert outcomes[0].pre_version == outcomes[0].post_version == state.version
    assert result.state is state
    assert Path(blob.storage_path).read_bytes() == b"original bytes"


@pytest.mark.asyncio
@pytest.mark.parametrize("malformed", [5, ""])
async def test_malformed_model_supplied_blob_ref_is_an_audited_repairable_refusal(tmp_path: Path, malformed: object) -> None:
    """Tier-3 admission: a malformed blob_ref in model options refuses, it does not raise."""
    harness = _harness(tmp_path)
    state = _incremental_base_state(tmp_path)
    output = _valid_pipeline_args(tmp_path)["outputs"][0]
    llm = _ScriptedProvider(
        _raw_tool_turn(
            "call_bad_ref",
            "set_output",
            {**output, "options": {**output["options"], "schema": {"mode": "observed", "blob_ref": malformed}}},
        ),
        _raw_tool_turn("call_repair", "set_metadata", {"patch": {"name": "repaired draft"}}),
        _raw_fake_llm_response(content="The repair awaits approval."),
    )
    with patch("litellm.acompletion", new=llm.complete), _record_phase3_outcomes(harness.service) as batches:
        result = await harness.service.compose(
            "Review this source change.",
            [],
            state,
            session_id=harness.session_id,
            user_id="proposal-prevalidation-user",
            user_message_id=harness.user_message_id,
        )
    proposals = await harness.sessions.list_composition_proposals(UUID(harness.session_id))
    assert [proposal.tool_call_id for proposal in proposals] == ["call_repair"]
    feedback = [message for message in llm.message_snapshots[1] if message.get("tool_call_id") == "call_bad_ref"]
    assert len(feedback) == 1
    payload = json.loads(feedback[0]["content"])
    assert payload["success"] is False
    assert payload["validation"]["errors"][0]["error_code"] == "proposal_blob_reference_malformed"
    assert "blob_ref" in feedback[0]["content"]
    outcomes = [outcome for batch in batches for outcome in batch if outcome.call.id == "call_bad_ref"]
    assert len(outcomes) == 1
    assert outcomes[0].pre_version == outcomes[0].post_version == state.version
    assert result.state is state


@pytest.mark.asyncio
async def test_complete_auto_raw_equality_leaves_existing_required_control_gaps_unchanged(tmp_path: Path) -> None:
    from elspeth.web.composer.pipeline_proposal import composition_content_hash
    from tests.integration.web.composer.test_freeform_required_controls import _fixture_graph, _required_textract_policy

    harness = _harness(tmp_path)
    view, snapshot = _required_textract_policy(tmp_path)
    current, arguments = await _fixture_graph(harness, view, snapshot, tmp_path)
    authored = deepcopy(arguments)
    await harness.sessions.update_composer_preferences(
        UUID(harness.session_id),
        trust_mode="auto_commit",
        density_default="high",
        actor="user:proposal-prevalidation-user",
    )
    llm = _ScriptedLLM(_tool_turn("call_complete_equal_controls", "set_pipeline", arguments))
    with (
        patch.object(harness.service._policy_context, "build", return_value=(snapshot, view)),
        patch.object(harness.service._provider_gateway, "_call_llm", new=llm),
        patch("elspeth.web.composer.tool_batch.execute_tool", wraps=real_execute_tool) as executor,
    ):
        result = await harness.service.compose(
            "Keep the current pipeline unchanged.",
            [],
            current,
            session_id=harness.session_id,
            user_id="proposal-prevalidation-user",
            user_message_id=harness.user_message_id,
        )
    executor.assert_not_called()
    assert result.state is current
    assert composition_content_hash(result.state) == composition_content_hash(current)
    assert {node.id for node in result.state.nodes} == {node.id for node in current.nodes}
    assert _count_rows(harness.engine, composition_states_table) == 0
    assert arguments == authored


@pytest.mark.asyncio
@pytest.mark.parametrize("replacement", ["inline", "existing-blob"], ids=["same-inline-bytes-new-custody", "only-blob-identity-changed"])
async def test_complete_auto_same_bytes_new_source_authority_is_published(tmp_path: Path, replacement: str) -> None:
    from elspeth.web.composer.pipeline_proposal import composition_content_hash
    from tests.helpers.session_fences import fenced_operation_context

    harness = _harness(tmp_path)
    arguments = _inline_pipeline_args(tmp_path)
    inline = arguments["source"]["inline_blob"]
    content = inline["content"].encode("utf-8")
    await harness.sessions.update_composer_preferences(
        UUID(harness.session_id),
        trust_mode="auto_commit",
        density_default="high",
        actor="user:proposal-prevalidation-user",
    )
    current_state_id = None
    if replacement == "inline":
        seed_llm = _ScriptedProvider(_raw_tool_turn("call_seed_inline_authority", "set_pipeline", arguments))
        with patch("litellm.acompletion", new=seed_llm.complete):
            seed_result = await harness.service.compose(
                "Prepare the first inline artifact.",
                [],
                _incremental_base_state(tmp_path),
                session_id=harness.session_id,
                user_id="proposal-prevalidation-user",
                user_message_id=harness.user_message_id,
            )
        current = seed_result.state
        assert len(seed_result.tool_invocations) == 1
        saved = await harness.sessions.get_current_state(UUID(harness.session_id))
        assert saved is not None
        current_state_id = str(saved.id)
        with harness.engine.connect() as conn:
            original = conn.execute(select(blobs_table)).one()
    else:
        del arguments["source"]["inline_blob"]
        with fenced_operation_context(harness.engine, harness.session_id, operation_kind=SessionOperationKind.CREATE) as context:
            original = await BlobServiceImpl(harness.engine, tmp_path).create_blob(
                UUID(harness.session_id),
                inline["filename"],
                content,
                inline["mime_type"],
                session_operation_context=context,
                origin=UserRequest(),
            )
            replacement_blob = await BlobServiceImpl(harness.engine, tmp_path).create_blob(
                UUID(harness.session_id),
                inline["filename"],
                content,
                inline["mime_type"],
                session_operation_context=context,
                origin=UserRequest(),
            )
        arguments["source"]["blob_id"] = str(original.id)
        snapshot = PluginAvailabilitySnapshot.for_trained_operator(harness.catalog)
        view = PolicyCatalogView.for_trained_operator(harness.catalog, snapshot)
        with fenced_operation_context(harness.engine, harness.session_id, operation_kind=SessionOperationKind.COMPOSE) as context:
            seeded = real_execute_tool(
                "set_pipeline",
                arguments,
                _incremental_base_state(tmp_path),
                view,
                plugin_snapshot=snapshot,
                data_dir=str(tmp_path),
                session_engine=harness.engine,
                session_id=harness.session_id,
                session_operation_context=context,
                session_operation_authority=harness.sessions.session_operation_authority,
                user_id="proposal-prevalidation-user",
                validate_arguments=True,
                require_data_dir_for_paths=True,
                raise_schema_argument_errors=True,
            )
        assert seeded.success and seeded.validation.is_valid
        current = seeded.updated_state
        arguments["source"]["blob_id"] = str(replacement_blob.id)
    assert current.sources and current.outputs
    assert current.sources["source"].options["blob_ref"] == str(original.id)
    llm = _ScriptedProvider(_raw_tool_turn("call_complete_new_authority", "set_pipeline", arguments))
    with (
        patch("litellm.acompletion", new=llm.complete),
        patch("elspeth.web.composer.tool_batch.execute_tool", wraps=real_execute_tool) as executor,
        _record_phase3_outcomes(harness.service) as batches,
    ):
        result = await harness.service.compose(
            "Use a new source artifact with the same bytes.",
            [],
            current,
            current_state_id=current_state_id,
            session_id=harness.session_id,
            user_id="proposal-prevalidation-user",
            user_message_id=harness.user_message_id,
        )
    executor.assert_called_once()
    assert result.state.version == current.version + 1
    assert composition_content_hash(result.state) != composition_content_hash(current)
    source = result.state.sources["source"]
    assert source.options["blob_ref"] != str(original.id)
    assert {key: value for key, value in source.options.items() if key not in {"path", "blob_ref"}} == {
        key: value for key, value in current.sources["source"].options.items() if key not in {"path", "blob_ref"}
    }
    if replacement == "existing-blob":
        assert source.options["blob_ref"] == str(replacement_blob.id)
    else:
        assert source.options[INTERPRETATION_REQUIREMENTS_KEY][0]["kind"] == "invented_source"
    assert result.state.nodes == current.nodes
    assert result.state.edges == current.edges
    assert result.state.outputs == current.outputs
    assert result.state.metadata == current.metadata
    assert len(result.tool_invocations) == 1
    invocation = result.tool_invocations[0]
    assert invocation.status is ComposerToolStatus.SUCCESS
    response = batches[0][0].response
    assert response.updated_state is result.state
    assert not any("unchanged" in hint.text for hint in response.post_call_hints)
    feedback = json.loads(_persisted_tool_content(harness, invocation.tool_call_id))
    assert feedback["version"] == current.version + 1
    assert "post_call_hints" not in feedback
    with harness.engine.connect() as conn:
        blobs = conn.execute(select(blobs_table)).all()
    assert len(blobs) == 2
    assert all(blob.status == "ready" and blob.content_hash == original.content_hash for blob in blobs)
    assert all(Path(blob.storage_path).read_bytes() == content for blob in blobs)
    assert _count_rows(harness.engine, composition_states_table) == (2 if replacement == "inline" else 1)
    published = await harness.sessions.get_current_state(UUID(harness.session_id))
    assert published is not None
    assert published.sources["source"]["options"]["blob_ref"] == source.options["blob_ref"]
    assert await harness.sessions.list_composition_proposals(UUID(harness.session_id)) == []
    if replacement == "existing-blob":
        assert len(llm.message_snapshots) == 2


@pytest.mark.asyncio
async def test_inline_same_text_with_new_blob_authority_is_a_real_change(tmp_path: Path) -> None:
    harness = _harness(tmp_path)
    state = _incremental_base_state(tmp_path)
    arguments = _inline_pipeline_args(tmp_path)
    candidates = []

    def record_candidate(*args: Any, **kwargs: Any) -> Any:
        candidate = real_build_set_pipeline_candidate(*args, **kwargs)
        candidates.append(candidate)
        return candidate

    first_llm = _ScriptedProvider(
        _raw_tool_turn("call_first_inline", "set_pipeline", arguments), _raw_fake_llm_response(content="Ready for review.")
    )
    with _approval_job(harness) as context:
        with (
            patch("litellm.acompletion", new=first_llm.complete),
            patch("elspeth.web.composer.tool_batch.build_set_pipeline_candidate", side_effect=record_candidate),
        ):
            await harness.service.compose(
                "Prepare inline data.",
                [],
                state,
                session_id=harness.session_id,
                user_id="proposal-prevalidation-user",
                user_message_id=harness.user_message_id,
                session_operation_context=context,
            )
        current = candidates[-1].result.updated_state
        assert candidates[-1].acceptable
        first_proposals = await harness.sessions.list_composition_proposals(UUID(harness.session_id))
        assert len(first_proposals) == 1
        original_blob_id = first_proposals[0].arguments_json["source"]["blob_id"]
        # Explicit approval keeps one composition proposal outstanding, so the user
        # settles the first before the second request can stage another.
        first_metadata = first_proposals[0].pipeline_metadata
        assert first_metadata is not None
        await harness.sessions.reject_pipeline_composition_proposal(
            session_id=UUID(harness.session_id),
            proposal_id=first_proposals[0].id,
            draft_hash=first_metadata.draft_hash,
            reason="operator_rejected",
            dispatch=None,
            session_operation_context=context,
            actor="user:proposal-prevalidation-user",
        )
        arguments["source"]["inline_blob"]["filename"] = "new-authority.csv"
        second_llm = _ScriptedProvider(
            _raw_tool_turn("call_new_inline_authority", "set_pipeline", arguments), _raw_fake_llm_response(content="Ready for review.")
        )
        with patch("litellm.acompletion", new=second_llm.complete):
            result = await harness.service.compose(
                "Prepare another inline artifact with identical content.",
                [],
                current,
                session_id=harness.session_id,
                user_id="proposal-prevalidation-user",
                user_message_id=harness.user_message_id,
                session_operation_context=context,
            )
    proposals = await harness.sessions.list_composition_proposals(UUID(harness.session_id))
    assert len(proposals) == 2
    second = next(proposal for proposal in proposals if proposal.tool_call_id == "call_new_inline_authority")
    assert second.arguments_json["source"]["blob_id"] != original_blob_id
    assert result.state is current
    with harness.engine.connect() as conn:
        rows = conn.execute(select(blobs_table.c.content_hash, blobs_table.c.storage_path)).all()
    assert len(rows) == 2
    assert rows[0].content_hash == rows[1].content_hash
    assert Path(rows[0].storage_path).read_bytes() == Path(rows[1].storage_path).read_bytes()


@pytest.mark.asyncio
async def test_auto_commit_set_pipeline_uses_candidate_builder_once(tmp_path: Path) -> None:
    harness = _harness(tmp_path)
    state = _incremental_base_state(tmp_path)
    await harness.sessions.update_composer_preferences(
        UUID(harness.session_id),
        trust_mode="auto_commit",
        density_default="high",
        actor="user:proposal-prevalidation-user",
    )
    llm = _ScriptedLLM(
        _tool_turn("call_auto", "set_pipeline", _valid_pipeline_args(tmp_path, metadata_name="auto")),
        _fake_llm_response(content="Applied."),
    )

    with (
        patch.object(harness.service._provider_gateway, "_call_llm", new=llm),
        patch(
            "elspeth.web.composer.tools.sessions._build_set_pipeline_candidate",
            wraps=real_build_admitted_set_pipeline_candidate,
        ) as builder,
        patch(
            "elspeth.web.composer.tool_batch.build_set_pipeline_candidate",
            wraps=real_build_set_pipeline_candidate,
        ) as batch_builder,
    ):
        result = await harness.service.compose(
            "Build and apply a pipeline.",
            [],
            state,
            session_id=harness.session_id,
            user_id="proposal-prevalidation-user",
            user_message_id=harness.user_message_id,
        )

    # One candidate build from the batch finalizer, and exactly one from the dispatched set_pipeline call.
    assert batch_builder.call_count == 1
    assert builder.call_count - batch_builder.call_count == 1
    assert result.state.version == state.version + 1
    assert await harness.sessions.list_composition_proposals(UUID(harness.session_id)) == []


def _compose_fence(harness: _Harness) -> SessionOperationContext:
    """Seed the session's retained fence and take a plain COMPOSE fence on it (no renewal task)."""
    with harness.engine.begin() as conn:
        seed_session_operation_fence(conn, harness.session_id, owner_instance_id="proposal-prevalidation-seed")
    return harness.sessions.session_operation_authority.acquire(
        session_id=UUID(harness.session_id),
        operation_kind=SessionOperationKind.COMPOSE,
        owner_instance_id=harness.sessions.session_operation_owner_instance_id,
        lease_seconds=120,
    )


def _take_over(harness: _Harness) -> None:
    """A successor takes the session: the compose fence expires and an archive operation acquires it."""
    from sqlalchemy import update

    with harness.engine.begin() as conn:
        conn.execute(
            update(session_operation_fences_table)
            .where(session_operation_fences_table.c.session_id == harness.session_id)
            .values(lease_expires_at=datetime(2000, 1, 1, tzinfo=UTC))
        )
    harness.sessions.session_operation_authority.acquire(
        session_id=UUID(harness.session_id),
        operation_kind=SessionOperationKind.ARCHIVE,
        owner_instance_id="custody-successor",
        lease_seconds=120,
    )


def _take_over_after_custody_read(harness: _Harness, monkeypatch: pytest.MonkeyPatch, *, synchronous: bool) -> list[Path]:
    """Arm after real persistence, then take over just after verification reads the settled file."""
    settled_path: Path | None = None
    fired: list[Path] = []
    open_content = pipeline_custody.open_blob_custody_content

    @contextmanager
    def read_then_take_over(path: Path, **identity: str) -> Iterator[BinaryIO]:
        with open_content(path, **identity) as handle:
            yield handle
        if path == settled_path and not fired:
            fired.append(path)
            _take_over(harness)

    if synchronous:
        persist = pipeline_custody._persist_blob_content

        def persist_then_arm(**kwargs: Any) -> BlobRecord:
            nonlocal settled_path
            record = persist(**kwargs)
            assert type(record) is BlobRecord
            settled_path = Path(record.storage_path)
            return record

        monkeypatch.setattr(pipeline_custody, "_persist_blob_content", persist_then_arm)
    else:
        reserve = BlobServiceImpl.reserve_inline_custody

        async def reserve_then_arm(
            service: BlobServiceImpl, request: InlineCustodyRequest, *, session_operation_context: SessionOperationContext, **effect: Any
        ) -> BlobRecord:
            nonlocal settled_path
            record = await reserve(service, request, session_operation_context=session_operation_context, **effect)
            settled_path = Path(record.storage_path)
            return record

        monkeypatch.setattr(BlobServiceImpl, "reserve_inline_custody", reserve_then_arm)

    monkeypatch.setattr(pipeline_custody, "open_blob_custody_content", read_then_take_over)
    return fired


def _record_custody_fence_losses(monkeypatch: pytest.MonkeyPatch) -> list[SessionOperationFenceLost]:
    """Record each fence loss that custody verification raises, without changing it."""
    real_verify = pipeline_custody.verify_finalized_pipeline_custody
    losses: list[SessionOperationFenceLost] = []

    def verify_and_record(*args: Any, **kwargs: Any) -> None:
        try:
            real_verify(*args, **kwargs)
        except SessionOperationFenceLost as lost:
            losses.append(lost)
            raise

    monkeypatch.setattr(pipeline_custody, "verify_finalized_pipeline_custody", verify_and_record)
    return losses


@contextmanager
def _record_turn_audit_attempts_after_fence_loss(
    service: ComposerServiceImpl, losses: list[SessionOperationFenceLost]
) -> Iterator[list[SessionOperationFenceLost]]:
    """Record each turn-audit attempt made after custody reports the fence lost."""
    attempts: list[SessionOperationFenceLost] = []
    persist = service._persist_turn_audit

    async def persist_and_record(**kwargs: Any) -> Any:
        if losses:
            attempts.append(losses[-1])
        return await persist(**kwargs)

    with patch.object(service, "_persist_turn_audit", new=persist_and_record):
        yield attempts


@pytest.mark.asyncio
async def test_proposal_custody_fence_loss_ends_the_turn_as_that_fence_loss(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A successor takes the session while proposal custody verifies its settled file.

    Custody reports the loss, and the turn ends with that same fence loss, the
    lapsed-lease outcome. The batch skips plugin-crash capture, the turn skips
    audit persistence, and no proposal is staged.
    """
    harness = _harness(tmp_path)
    state = _incremental_base_state(tmp_path)
    context = _compose_fence(harness)
    losses = _record_custody_fence_losses(monkeypatch)
    fired = _take_over_after_custody_read(harness, monkeypatch, synchronous=False)
    llm = _ScriptedProvider(_raw_tool_turn("call_custody_takeover", "set_pipeline", _inline_pipeline_args(tmp_path)))

    with (
        patch("litellm.acompletion", new=llm.complete),
        patch.object(ComposerPluginCrashError, "capture", wraps=ComposerPluginCrashError.capture) as crash_capture,
        _record_turn_audit_attempts_after_fence_loss(harness.service, losses) as audit_attempts,
        pytest.raises(SessionOperationFenceLost) as caught,
    ):
        await harness.service.compose(
            "Build a reviewed inline pipeline.",
            [],
            state,
            session_id=harness.session_id,
            user_id="proposal-prevalidation-user",
            user_message_id=harness.user_message_id,
            session_operation_context=context,
        )

    assert len(fired) == 1
    assert len(losses) == 1
    crash_capture.assert_not_called()
    assert audit_attempts == []
    assert caught.value is losses[0]
    assert caught.value.reason is FenceLossReason.STALE_EPOCH
    assert await harness.sessions.list_composition_proposals(UUID(harness.session_id)) == []


@pytest.mark.asyncio
async def test_applied_set_pipeline_fence_loss_ends_the_turn_as_that_fence_loss(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Synchronous prompt custody loses its fence during an auto-commit ``set_pipeline`` dispatch.

    A successor takes the session after verification reads the settled prompt.
    The turn ends with that proof's fence loss. It skips plugin-crash capture
    and audit persistence, and no state is applied.
    """
    harness = _harness(tmp_path)
    state = _incremental_base_state(tmp_path)
    await harness.sessions.update_composer_preferences(
        UUID(harness.session_id),
        trust_mode="auto_commit",
        density_default="high",
        actor="user:proposal-prevalidation-user",
    )
    context = _compose_fence(harness)
    losses = _record_custody_fence_losses(monkeypatch)
    fired = _take_over_after_custody_read(harness, monkeypatch, synchronous=True)
    prompt = "Summarize {{ row.value }}."
    llm = _ScriptedProvider(_raw_tool_turn("call_auto_takeover", "set_pipeline", _inline_prompt_pipeline_args(tmp_path, prompt)))

    with (
        patch("litellm.acompletion", new=llm.complete),
        patch.object(ComposerPluginCrashError, "capture", wraps=ComposerPluginCrashError.capture) as crash_capture,
        _record_turn_audit_attempts_after_fence_loss(harness.service, losses) as audit_attempts,
        pytest.raises(SessionOperationFenceLost) as caught,
    ):
        await harness.service.compose(
            f"Build and apply a pipeline using this prompt: {prompt}",
            [],
            state,
            session_id=harness.session_id,
            user_id="proposal-prevalidation-user",
            user_message_id=harness.user_message_id,
            session_operation_context=context,
        )

    assert len(fired) == 1
    assert len(losses) == 1
    crash_capture.assert_not_called()
    assert audit_attempts == []
    assert caught.value is losses[0]
    assert caught.value.reason is FenceLossReason.STALE_EPOCH
    assert _count_rows(harness.engine, composition_states_table) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("publisher", "repair_batch"),
    [
        ("canonical", "later"),
        ("ordinary", "later"),
        # Explicit approval refuses a response carrying two composition-changing
        # mutations before either is published, so a same-response repair exists
        # only beside the blob-only ("ordinary") publisher.
        ("ordinary", "same"),
    ],
)
async def test_publication_resource_race_refuses_once_then_allows_valid_repair(tmp_path: Path, publisher: str, repair_batch: str) -> None:
    from sqlalchemy import update

    from tests.helpers.session_fences import fenced_operation_context

    harness = _harness(tmp_path)
    state = _incremental_base_state(tmp_path)
    if publisher == "canonical":
        tool_name, arguments = "set_pipeline", _inline_pipeline_args(tmp_path)
    elif publisher == "ordinary":
        with fenced_operation_context(harness.engine, harness.session_id, operation_kind=SessionOperationKind.CREATE) as operation:
            blob = await BlobServiceImpl(harness.engine, tmp_path).create_blob(
                UUID(harness.session_id),
                "retained.txt",
                b"original",
                "text/plain",
                created_by="assistant",
                session_operation_context=operation,
                origin=UserRequest(),
            )
        tool_name, arguments = "delete_blob", {"blob_id": uuid_spelling(str(blob.id), "braced")}
    else:
        raise AssertionError(publisher)

    api = harness.sessions.create_composition_proposal if publisher == "ordinary" else harness.sessions.create_pipeline_composition_proposal
    calls = []

    async def change_resource_then_create(**kwargs: Any) -> Any:
        calls.append(kwargs)
        with harness.engine.begin() as conn:
            assert conn.execute(select(func.count()).select_from(blobs_table)).scalar_one() > 0
            conn.execute(update(blobs_table).values(status="pending" if len(calls) == 1 else "ready"))
        return await api(**kwargs)

    # One repair: a second composition proposal could not be staged while the first is pending.
    repair_count = 1
    repair_calls = tuple(
        {"id": f"call_repaired_{index}", "name": "set_metadata", "arguments": {"patch": {"name": f"repair-{index}"}}}
        for index in range(repair_count)
    )
    repair_ids = tuple(call["id"] for call in repair_calls)
    if repair_batch == "same":
        # The refusal and the admitted proposal share one batch and one counter.
        responses = (_raw_fake_llm_response(tool_calls=({"id": "call_raced", "name": tool_name, "arguments": arguments}, *repair_calls)),)
    else:
        responses = (_raw_tool_turn("call_raced", tool_name, arguments), _raw_fake_llm_response(tool_calls=repair_calls))
    llm = _ScriptedProvider(*responses, _raw_fake_llm_response(content="The repair awaits approval."))
    dispatches = []
    dispatch = harness.service._dispatch_tool_batch

    async def record_dispatch(**kwargs: Any) -> Any:
        dispatched = await dispatch(**kwargs)
        dispatches.append(dispatched[0])
        return dispatched

    with (
        _approval_job(harness) as context,
        patch("litellm.acompletion", new=llm.complete),
        patch.object(
            harness.sessions,
            "create_composition_proposal" if publisher == "ordinary" else "create_pipeline_composition_proposal",
            new=change_resource_then_create,
        ),
        patch.object(harness.service, "_dispatch_tool_batch", new=record_dispatch),
        patch("elspeth.web.composer.tool_batch.execute_tool", wraps=real_execute_tool) as handlers,
    ):
        result = await harness.service.compose(
            "Prepare this change.",
            [],
            state,
            session_id=harness.session_id,
            user_id="proposal-prevalidation-user",
            user_message_id=harness.user_message_id,
            session_operation_context=context,
        )
    assert len(calls) == (1 if publisher == "canonical" else 1 + repair_count)
    assert [call.args[0] for call in handlers.call_args_list] == ["set_metadata"] * repair_count
    assert [len(dispatched.tool_outcomes) for dispatched in dispatches] == ([2] if repair_batch == "same" else [1, 1])
    assert dispatches[0].mutation_success_observed is False
    feedback = [message for message in llm.message_snapshots[1] if message.get("tool_call_id") == "call_raced"]
    assert len(feedback) == 1
    payload = json.loads(feedback[0]["content"])
    assert payload["success"] is False
    assert payload["validation"]["errors"][0]["error_code"] == "proposal_resource_unavailable"
    persisted = _persisted_tool_content(harness, "call_raced")
    assert json.loads(persisted)["validation"]["errors"][0]["error_code"] == "proposal_resource_unavailable"
    assert payload["version"] == state.version
    assert payload["affected_nodes"] == []
    assert "validation_delta" not in payload
    assert [inv.tool_call_id for inv in result.tool_invocations] == ["call_raced", *repair_ids]
    assert len(result.tool_invocations) == 1 + repair_count
    with harness.engine.connect() as conn:
        persisted_invocation_ids = (
            conn.execute(select(chat_messages_table.c.tool_call_id).where(chat_messages_table.c.role == "tool")).scalars().all()
        )
    assert len(persisted_invocation_ids) == 1 + repair_count
    assert set(persisted_invocation_ids) == {"call_raced", *repair_ids}
    assert result.tool_invocations[0].status is ComposerToolStatus.FAILED
    assert len([outcome for dispatched in dispatches for outcome in dispatched.tool_outcomes if outcome.call.id == "call_raced"]) == 1
    proposals = await harness.sessions.list_composition_proposals(UUID(harness.session_id))
    assert len(proposals) == repair_count
    assert {proposal.tool_call_id for proposal in proposals} == set(repair_ids)
    assert _count_rows(harness.engine, proposal_events_table) == repair_count
    assert _count_rows(harness.engine, composition_states_table) == 0
    assert result.state is state
