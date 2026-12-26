"""End-to-end mocked-LLM integration coverage for the convergence-suite scenarios.

Each scenario in ``evals/composer-rgr/scenarios/convergence-suite/`` is a
JSON contract that the live RGR harness uses against a real LLM. Without
mocked-LLM coverage the contracts are checked only by the synthetic-state
sanity tests in ``test_convergence_scenarios.py`` — which proves the green
criteria are jointly satisfiable but does NOT prove the composer's
``_compose_loop`` actually drives a real session through that satisfaction.

These tests close the loop:

  * Real ``ComposerServiceImpl`` with a real session DB and real seeded
    blob (when the scenario uses an inline blob).
  * ``_call_llm`` mocked at the network seam — scripted assistant turns
    drive the conversation through ``_compose_loop`` exactly as the live
    harness would, producing authentic state mutations via real
    ``execute_tool`` calls.
  * After ``compose()`` returns, the resulting state is serialised via
    ``state.to_dict()`` (with ``is_valid`` and ``composer_meta`` added
    matching the API persistence shape) and fed to
    ``evals.lib.composer_rgr_score.score`` against the scenario file.
  * Verdict assertions pin both convergence behaviour (repair-turn count)
    and scoring outcome (GREEN against the scenario contract).

Bugs that would land silently otherwise:

  * The compose loop emits a state shape that diverges from
    ``CompositionState.to_dict()`` — the score function would silently
    AMBER on missing keys.
  * A regression in ``_attempt_proof_repair`` that fails to clear the
    blocking diagnostic before finalisation — the live RGR harness would
    catch this only after burning LLM credits.
  * A scenario whose green criteria are no longer aligned with the proof
    step's blocking diagnostics — the only way to detect drift between
    the scenario contract and the runtime is to drive both together.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast
from unittest.mock import AsyncMock, patch
from uuid import UUID, uuid4

import pytest
import structlog
from evals.lib.composer_rgr_score import score
from pydantic import SecretBytes
from sqlalchemy.pool import StaticPool

from elspeth.contracts.composer_interpretation import InterpretationKind
from elspeth.contracts.prompt_guard import PromptGuardCall, PromptGuardCallResult, PromptGuardDecision
from elspeth.contracts.session_operation import SessionOperationContext, SessionOperationKind
from elspeth.web.blobs.service import content_hash as _content_hash
from elspeth.web.composer._compose_loop_carriers import _AdmittedLLMCompletion
from elspeth.web.composer.prompt_guard import PromptGuardMount
from elspeth.web.composer.provider_gateway import _admit_composer_llm_completion
from elspeth.web.composer.service import ComposerServiceImpl
from elspeth.web.composer.state import CompositionState, PipelineMetadata
from elspeth.web.config import WebSettings
from elspeth.web.execution.schemas import ValidationError, ValidationReadiness, ValidationResult
from elspeth.web.execution.validation_memo import BlobReadLog
from elspeth.web.plugin_policy.models import PluginAvailabilitySnapshot
from elspeth.web.sessions.engine import create_session_engine
from elspeth.web.sessions.models import blobs_table, sessions_table
from elspeth.web.sessions.schema import initialize_session_schema
from elspeth.web.sessions.service import SessionServiceImpl
from elspeth.web.sessions.telemetry import build_sessions_telemetry
from tests.fixtures.identities import ensure_test_identity, grant_test_pipeline_user
from tests.helpers.prompt_guard_clients import SingleCallPromptGuardClient
from tests.helpers.session_fences import seed_session_operation_fence
from tests.unit.web.composer._helpers import _clean_advisor_checkpoint
from tests.unit.web.composer._helpers import (
    _stub_advisor_end_gate_clean as _stub_advisor_end_gate_clean,
)

_REPO_ROOT = Path(__file__).resolve().parents[3]
_SUITE = _REPO_ROOT / "evals" / "composer-rgr" / "scenarios" / "convergence-suite"

requires_scenario_corpus = pytest.mark.skipif(
    not _SUITE.exists(),
    reason="composer-rgr scenario corpus is intentionally untracked; populate evals/composer-rgr locally to run these tests",
)


def _passing_preflight() -> ValidationResult:
    return ValidationResult(
        is_valid=True,
        checks=[],
        errors=[],
        readiness=ValidationReadiness(authoring_valid=True, execution_ready=True, completion_ready=True, blockers=[]),
    )


# --------------------------------------------------------------------------
# Mock-LLM-response plumbing — same shape as test_service.py uses, kept
# local so this file is independent.
# --------------------------------------------------------------------------


@dataclass
class _FakeFn:
    name: str
    arguments: str


@dataclass
class _FakeTC:
    id: str
    function: _FakeFn


@dataclass
class _FakeMsg:
    content: str | None
    tool_calls: list[_FakeTC] | None


@dataclass
class _FakeChoice:
    message: _FakeMsg


@dataclass
class _FakeLLMResponse:
    choices: list[_FakeChoice]


def _llm_response(content: str | None = None, tool_calls: list[dict[str, Any]] | None = None) -> _AdmittedLLMCompletion:
    fakes: list[_FakeTC] | None = None
    if tool_calls:
        fakes = [
            _FakeTC(
                id=tc["id"],
                function=_FakeFn(
                    name=tc["name"],
                    arguments=json.dumps({"pipeline": tc["arguments"]} if tc["name"] == "set_pipeline" else tc["arguments"]),
                ),
            )
            for tc in tool_calls
        ]
    response = _FakeLLMResponse(choices=[_FakeChoice(message=_FakeMsg(content=content, tool_calls=fakes))])
    return _admit_composer_llm_completion(response)


# --------------------------------------------------------------------------
# Test infrastructure: real catalog + real session engine + per-scenario blob
# --------------------------------------------------------------------------


class _AllowPromptGuard(SingleCallPromptGuardClient):
    @property
    def adapter(self) -> str:
        return "controlled-convergence"

    @property
    def policy_fingerprint(self) -> str:
        return "a" * 64

    @property
    def timeout_seconds(self) -> float:
        return 1.0

    async def inspect_call(self, call: PromptGuardCall) -> PromptGuardCallResult:
        return PromptGuardCallResult(PromptGuardDecision("allow", "clean"))


@pytest.fixture(autouse=True)
def _configured_prompt_guard_dependencies(monkeypatch: pytest.MonkeyPatch) -> None:
    """Supply detector dependencies while preserving required-mode admission."""
    monkeypatch.setattr(
        "elspeth.web.composer.provider_gateway.build_prompt_guard_mount",
        lambda _settings: PromptGuardMount(_AllowPromptGuard()),
    )
    monkeypatch.setattr(
        "elspeth.web.composer.service.build_prompt_guard_mount",
        lambda _settings: PromptGuardMount(_AllowPromptGuard()),
    )


def _real_catalog() -> Any:
    """Real PluginManager + CatalogService for authentic schema prevalidation.

    The recipe / proof-step pipelines exercise schema prevalidation on
    csv/llm/type_coerce/json plugins. Mocking the catalog forces fabricated
    schemas; the real catalog is cheap (builtin registration only).
    """
    from elspeth.plugins.infrastructure.manager import PluginManager
    from elspeth.web.catalog.service import CatalogServiceImpl

    pm = PluginManager()
    pm.register_builtin_plugins()
    return CatalogServiceImpl(pm)


def _make_settings(data_dir: Path) -> WebSettings:
    return WebSettings(
        data_dir=data_dir,
        composer_max_composition_turns=15,
        composer_context_max_prompt_tokens=200_000,
        composer_max_discovery_turns=10,
        composer_timeout_seconds=85.0,
        composer_rate_limit_per_minute=10,
        shareable_link_signing_key=SecretBytes(b"\x00" * 32),
    )


@pytest.mark.parametrize("missing_role", ["composer", "advisor"])
def test_convergence_fixture_preserves_required_guard_admission(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, missing_role: str) -> None:
    module = "provider_gateway" if missing_role == "composer" else "service"
    monkeypatch.setattr(f"elspeth.web.composer.{module}.build_prompt_guard_mount", lambda _settings: None)
    service = ComposerServiceImpl.for_trained_operator(catalog=_real_catalog(), settings=_make_settings(tmp_path))

    availability = service.get_availability()

    assert not availability.available
    assert availability.reason == f"Composer is unavailable: required prompt guard configuration is missing for {missing_role}."


def _session_engine() -> tuple[Any, str, SessionServiceImpl, SessionOperationContext]:
    """One in-memory session plus the exact COMPOSE authority a compose turn requires.

    The compose-turn audit persist refuses to run without an exact
    session-operation context, so the harness mints one through the
    PRODUCTION authority (no fake, no optional-context arm): the hand-inserted
    session row first receives the released epoch-1 fence the lifecycle would
    have written, then a real COMPOSE lease is acquired on it. The lease
    spans the whole scenario (real preflights run inside), so it is longer
    than the HTTP default. The engine dies with the test; nothing contends
    for the lease, so no release is needed.
    """
    engine = create_session_engine(
        "sqlite:///:memory:",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    initialize_session_schema(engine)
    sessions_service = SessionServiceImpl(
        engine,
        data_dir=None,
        telemetry=build_sessions_telemetry(),
        log=structlog.get_logger("test.convergence-scenarios"),
        session_operation_lease_seconds=600,
    )
    session_id = str(uuid4())
    now = datetime.now(UTC)
    with engine.begin() as conn:
        ensure_test_identity(conn, identity_id="test-user")
        grant_test_pipeline_user(conn, identity_id="test-user")
        conn.execute(
            sessions_table.insert().values(
                id=session_id,
                user_id="test-user",
                auth_provider_type="local",
                trust_mode="auto_commit",
                title="Convergence Test",
                created_at=now,
                updated_at=now,
            )
        )
        seed_session_operation_fence(conn, session_id, owner_instance_id=sessions_service.session_operation_owner_instance_id)
    compose_context = sessions_service.session_operation_authority.acquire(
        session_id=UUID(session_id),
        operation_kind=SessionOperationKind.COMPOSE,
        owner_instance_id=sessions_service.session_operation_owner_instance_id,
        lease_seconds=sessions_service.session_operation_lease_seconds,
    )
    return engine, session_id, sessions_service, compose_context


def _seed_blob(engine: Any, session_id: str, *, body: bytes, filename: str, mime_type: str, storage_dir: Path) -> str:
    blob_id = str(uuid4())
    storage_dir.mkdir(parents=True, exist_ok=True)
    storage_path = storage_dir / f"{blob_id}_{filename}"
    storage_path.write_bytes(body)
    with engine.begin() as conn:
        conn.execute(
            blobs_table.insert().values(
                id=blob_id,
                session_id=session_id,
                filename=filename,
                mime_type=mime_type,
                size_bytes=len(body),
                content_hash=_content_hash(body),
                storage_path=str(storage_path),
                created_at=datetime.now(UTC),
                created_by="user",
                source_description=None,
                status="ready",
            )
        )
    return blob_id


def _empty_state() -> CompositionState:
    return CompositionState(
        source=None,
        nodes=(),
        edges=(),
        outputs=(),
        metadata=PipelineMetadata(),
        version=1,
    )


def _composer_meta_for(result: Any) -> dict[str, Any]:
    """Build the composer_meta dict the score function consumes.

    Mirrors what ``_state_data_from_composer_state`` writes when the API
    persists the compose result (see web/sessions/routes.py).
    """
    return {"repair_turns_used": result.repair_turns_used}


def _state_dict_for_scoring(result: Any) -> dict[str, Any]:
    """Build the score-function input dict from a ComposerComposeResult.

    The score function consumes ``state.get('is_valid')``,
    ``state.get('source')``, ``state.get('nodes')``, ``state.get('outputs')``,
    and ``state.get('composer_meta')``. ``CompositionState.to_dict()`` covers
    source/nodes/outputs but does not include is_valid (a runtime
    determination from preflight), structured runtime validation error codes,
    or composer_meta (from the result wrapper). Compose them here so scoring
    sees the same run-defining facts the mocked harness asserted.
    """
    state_dict = result.state.to_dict()
    state_dict["is_valid"] = bool(result.runtime_preflight is not None and result.runtime_preflight.is_valid)
    if result.runtime_preflight is not None and result.runtime_preflight.errors:
        state_dict["validation_errors"] = [
            {"error_code": error.error_code, "message": error.message} for error in result.runtime_preflight.errors
        ]
    state_dict["composer_meta"] = _composer_meta_for(result)
    return cast("dict[str, Any]", state_dict)


def _load_scenario(name: str) -> dict[str, Any]:
    return cast("dict[str, Any]", json.loads((_SUITE / name / "scenario.json").read_text()))


@pytest.fixture(autouse=True)
def _composer_available_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    """Bypass real availability check (no API key needed in tests)."""
    from elspeth.web.composer.service import ComposerAvailability

    def _available(**kwargs: object) -> ComposerAvailability:
        return ComposerAvailability(available=True, model=str(kwargs["model"]), provider="test")

    monkeypatch.setattr("elspeth.web.composer.service.compute_availability", _available)


@pytest.fixture(autouse=True)
def _composer_to_thread_uses_test_worker(monkeypatch: pytest.MonkeyPatch) -> None:
    """Run composer to_thread seams through a deterministic worker."""
    import asyncio

    real_to_thread = asyncio.to_thread

    async def _shim(func: Any, *args: Any, **kwargs: Any) -> Any:
        return await real_to_thread(func, *args, **kwargs)

    monkeypatch.setattr("elspeth.web.composer.service.asyncio.to_thread", _shim)


# --------------------------------------------------------------------------
# Scenario 1: csv-classifier
#
# Drive the LLM through the recipe-equivalent shape directly via tool calls
# (set_pipeline) so the test exercises the same prevalidation/proof path the
# live RGR harness would. Triggers csv_fixed_schema_omits_observed_columns
# on turn 1 by declaring a fixed schema with only one of the five observed
# columns; turn 2 claims completion → schema repair fires; turn 3 patches the
# source schema to mode=observed; turn 4 claims completion → the mandatory
# llm_prompt_template interpretation review re-prompts (turn 5) → GREEN. The
# authored prompt_template now requires an interpretation review, adding a second
# forced repair turn on top of the schema fix. A sixth, reply-stage call
# explains the pending reviews without spending another repair turn.
# --------------------------------------------------------------------------


@requires_scenario_corpus
class TestCsvClassifierScenario:
    """End-to-end mocked-LLM run for the csv-classifier convergence scenario."""

    @pytest.mark.asyncio
    async def test_csv_classifier_converges_in_two_repair_turns(self, tmp_path: Path) -> None:
        engine, session_id, sessions_service, compose_context = _session_engine()
        # Five observed columns, mirroring the scenario's prompt CSV.
        body = b"ticket_id,customer_name,subject,body,received_at\nT-001,Alice,Issue,desc,2026-05-06\n"
        blob_id = _seed_blob(
            engine,
            session_id,
            body=body,
            filename="tickets.csv",
            mime_type="text/csv",
            storage_dir=tmp_path / "blobs" / session_id,
        )

        catalog = _real_catalog()
        settings = _make_settings(tmp_path)
        service = ComposerServiceImpl.for_trained_operator(
            catalog=catalog,
            settings=settings,
            sessions_service=sessions_service,
            session_engine=engine,
        )

        # Turn 1: blocking pipeline — fixed schema declaring only ticket_id,
        # omitting the other four observed columns. on_validation_failure=
        # discard makes it the documented all-row-drop hazard.
        turn1 = _llm_response(
            content=None,
            tool_calls=[
                {
                    "id": "call_set",
                    "name": "set_pipeline",
                    "arguments": {
                        "source": {
                            "plugin": "csv",
                            "blob_id": blob_id,
                            "on_success": "rows",
                            "options": {
                                "schema": {"mode": "fixed", "fields": ["ticket_id: str"]},
                            },
                            "on_validation_failure": "discard",
                        },
                        "nodes": [
                            {
                                "id": "classifier",
                                "node_type": "transform",
                                "plugin": "llm",
                                "input": "rows",
                                "on_success": "labelled",
                                "on_error": "discard",
                                "options": {
                                    "provider": "openrouter",
                                    "model": "anthropic/claude-3.5-sonnet",
                                    "api_key": {"secret_ref": "OPENROUTER_API_KEY"},
                                    "system_prompt": "You classify support tickets by urgency. Return only the urgency label.",
                                    "prompt_template": "Classify {{ row['subject'] }}",
                                    "response_field": "urgency",
                                    "schema": {"mode": "observed"},
                                    "required_input_fields": ["subject"],
                                },
                            }
                        ],
                        "edges": [],
                        "outputs": [
                            {
                                "sink_name": "labelled",
                                "plugin": "json",
                                "options": {
                                    "path": "outputs/labelled.jsonl",
                                    "format": "jsonl",
                                    "schema": {"mode": "observed"},
                                    "mode": "write",
                                    "collision_policy": "auto_increment",
                                },
                                "on_write_failure": "discard",
                            }
                        ],
                        "metadata": {"name": "csv-classifier"},
                    },
                },
            ],
        )
        # Turn 2: claim completion → proof gate fires
        turn2 = _llm_response(content="All set.", tool_calls=None)
        # Turn 3: repair — switch to observed mode while preserving the complete
        # field guarantee verified from the seeded CSV's only row.
        turn3 = _llm_response(
            content=None,
            tool_calls=[
                {
                    "id": "call_repair",
                    "name": "patch_source_options",
                    "arguments": {
                        "patch": {
                            "schema": {
                                "mode": "observed",
                                "guaranteed_fields": ["ticket_id", "customer_name", "subject", "body", "received_at"],
                            }
                        }
                    },
                },
            ],
        )
        # Turn 4: claim completion → the schema is fixed, but the LLM node's
        # model (anthropic/claude-3.5-sonnet) is now an ORPHANED llm_model_choice
        # interpretation site (no matching pending review event). The fail-closed
        # orphan gate (commit 33f05f186) injects the second forced repair, naming
        # the orphaned handoff and instructing request_interpretation_review.
        turn4 = _llm_response(content="Repaired and ready.", tool_calls=None)
        # Turn 5 (surfacing repair): the model surfaces the llm_model_choice review
        # via request_interpretation_review, creating a pending event. This turns
        # the orphan into a RESOLVABLE pending handoff. (The sibling
        # llm_prompt_template review is backend-auto-surfaced at finalization, so
        # the model only has to surface the model_choice one here.)
        turn_surface_model_choice = _llm_response(
            content=None,
            tool_calls=[
                {
                    "id": "call_model_choice_review",
                    "name": "request_interpretation_review",
                    "arguments": {
                        "affected_node_id": "classifier",
                        "kind": "llm_model_choice",
                        "user_term": "llm_model_choice:classifier",
                        "llm_draft": "anthropic/claude-3.5-sonnet",
                    },
                },
            ],
        )
        review_reply = "The source schema now preserves all ticket columns. Please review the classifier's model and prompt."
        turn_review_reply = _llm_response(content=review_reply)

        empty = _empty_state()
        # NOTE: _runtime_preflight is deliberately NOT patched. An always-pass
        # patch would mask the truth that a model-bearing pipeline ends compose()
        # at is_valid=false (reviews surfaced, pending out-of-loop resolution).
        # The REAL preflight is what makes is_valid honest here.
        with patch.object(service._provider_gateway, "_call_llm", new_callable=AsyncMock) as mock_llm:
            # Six LLM calls / two forced repair turns (Branch B terminal state):
            #   1. set_pipeline (fixed schema omitting four observed columns)
            #   2. claim completion → REPAIR 1 (preflight: schema omits columns)
            #   3. patch_source_options → schema=observed
            #   4. claim completion → REPAIR 2 (orphan gate: llm_model_choice on
            #      'classifier' has no pending review event)
            #   5. request_interpretation_review (llm_model_choice) → pending event
            #      and terminal user-action handoff. Both interpretation
            #      reviews (llm_prompt_template auto-surfaced + llm_model_choice
            #      surfaced) are now RESOLVABLE, with zero orphans. The terminal
            #      preflight is invalid-but-pending, so the finalize path SKIPS the
            #      "runtime preflight failed" suffix → clean message, is_valid=false.
            #   6. explanation of the pending review, not a repair; ordinary
            #      authoring tools are unavailable, but recovery controls remain.
            mock_llm.side_effect = [turn1, turn2, turn3, turn4, turn_surface_model_choice, turn_review_reply]
            result = await service.compose(
                "Classify these tickets",
                [],
                empty,
                session_id=session_id,
                user_id="test-user",
                session_operation_context=compose_context,
            )

        # Convergence behaviour: two forced repair turns (schema-mode repair +
        # the orphan-gate repair that surfaces the llm_model_choice review).
        assert mock_llm.call_count == 6, f"expected 6 LLM calls, got {mock_llm.call_count}"
        assert [tool["function"]["name"] for tool in mock_llm.call_args_list[-1].args[1]] == [
            "handoff_to_user",
            "restore_parked_graph",
        ]
        assert review_reply in result.message
        assert result.repair_turns_used == 2, f"expected 2 repair turns, got {result.repair_turns_used}"

        # The terminal state is the honest Branch-B converged shape: a model-
        # bearing pipeline whose mandatory reviews are SURFACED but not yet
        # resolved (resolution is the out-of-loop resolve_interpretation_event
        # API). is_valid is false (not-yet-runnable), the blocking errors are the
        # resolvable interpretation_review_pending handoff (NOT the orphaned
        # variant), and the terminal message carries no build-failure sentinel.
        assert result.runtime_preflight is not None
        assert result.runtime_preflight.is_valid is False
        assert all(err.error_code == "interpretation_review_pending" for err in result.runtime_preflight.errors), (
            f"expected only pending (not orphaned) handoffs; got {[e.error_code for e in result.runtime_preflight.errors]}"
        )
        assert "runtime preflight failed" not in (result.message or "").lower()
        # Both required reviews were surfaced (zero orphans): the auto-surfaced
        # prompt_template review and the model-surfaced model_choice review.
        pending_events = await sessions_service.list_interpretation_events(UUID(session_id), status="pending")
        pending_kinds = {event.kind for event in pending_events}
        assert InterpretationKind.LLM_MODEL_CHOICE in pending_kinds
        assert InterpretationKind.LLM_PROMPT_TEMPLATE in pending_kinds

        # Score against the scenario file. GREEN now means: structurally correct,
        # both reviews surfaced (zero orphans, guarded by the retained sentinel),
        # within the repair budget — with is_valid reflecting pending-resolution.
        scenario = _load_scenario("csv-classifier")
        assistant_messages = [{"role": "assistant", "content": result.message or ""}]
        state_dict = _state_dict_for_scoring(result)
        verdict = score(scenario, assistant_messages, state_dict, state_origin="mocked_harness")

        assert verdict["verdict"] == "GREEN", (
            f"csv-classifier did not score GREEN. red={verdict['red_reasons']} amber={verdict['amber_reasons']}"
        )


# --------------------------------------------------------------------------
# Scenario 2: numeric-gate
#
# The proof step blocks the direct observed-CSV -> numeric-gate failure shape
# with gate_expression_type_mismatch_against_source_schema. A first-pass
# success path still exists when the model uses the recipe-equivalent
# type_coerce + gate + 2 outputs shape immediately.
# --------------------------------------------------------------------------


@requires_scenario_corpus
class TestNumericGateScenario:
    """End-to-end mocked-LLM run for the numeric-gate convergence scenario.

    One test pins the first-pass success path. The sibling test pins the
    proof-repair path for the historical direct observed-CSV numeric gate
    mismatch.
    """

    @pytest.mark.asyncio
    async def test_numeric_gate_first_pass_success(self, tmp_path: Path) -> None:
        engine, session_id, sessions_service, compose_context = _session_engine()
        body = b"order_id,customer,price,shipped_at\nO-1,Alice,49.95,2026-05-01\nO-2,Bob,150.00,2026-05-02\n"
        blob_id = _seed_blob(
            engine,
            session_id,
            body=body,
            filename="orders.csv",
            mime_type="text/csv",
            storage_dir=tmp_path / "blobs" / session_id,
        )

        catalog = _real_catalog()
        settings = _make_settings(tmp_path)
        service = ComposerServiceImpl.for_trained_operator(
            catalog=catalog,
            settings=settings,
            sessions_service=sessions_service,
            session_engine=engine,
        )

        # Single-turn build: type_coerce on price + gate + two outputs.
        turn1 = _llm_response(
            content=None,
            tool_calls=[
                {
                    "id": "call_set",
                    "name": "set_pipeline",
                    "arguments": {
                        "source": {
                            "plugin": "csv",
                            "blob_id": blob_id,
                            "on_success": "rows",
                            "options": {"schema": {"mode": "observed"}},
                            "on_validation_failure": "discard",
                        },
                        "nodes": [
                            {
                                "id": "coerce_numeric",
                                "node_type": "transform",
                                "plugin": "type_coerce",
                                "input": "rows",
                                "on_success": "numeric_rows",
                                "on_error": "discard",
                                "options": {
                                    "schema": {"mode": "observed"},
                                    "conversions": [{"field": "price", "to": "float"}],
                                },
                            },
                            {
                                "id": "threshold_gate",
                                "node_type": "gate",
                                "on_error": "discard",
                                "input": "numeric_rows",
                                "condition": "row['price'] >= 100.0",
                                "routes": {"true": "high", "false": "low"},
                            },
                        ],
                        "edges": [],
                        "outputs": [
                            {
                                "sink_name": "high",
                                "plugin": "json",
                                "options": {
                                    "path": "outputs/high.jsonl",
                                    "format": "jsonl",
                                    "schema": {"mode": "observed"},
                                    "mode": "write",
                                    "collision_policy": "auto_increment",
                                },
                                "on_write_failure": "discard",
                            },
                            {
                                "sink_name": "low",
                                "plugin": "json",
                                "options": {
                                    "path": "outputs/low.jsonl",
                                    "format": "jsonl",
                                    "schema": {"mode": "observed"},
                                    "mode": "write",
                                    "collision_policy": "auto_increment",
                                },
                                "on_write_failure": "discard",
                            },
                        ],
                        "metadata": {"name": "numeric-gate"},
                    },
                },
            ],
        )
        # Turn 2: claim completion. No blocking diagnostic for this scenario,
        # so the proof gate returns False and the loop terminates cleanly.
        turn2 = _llm_response(content="Pipeline ready.", tool_calls=None)

        passing_preflight = _passing_preflight()
        empty = _empty_state()
        with (
            patch.object(service._provider_gateway, "_call_llm", new_callable=AsyncMock) as mock_llm,
            patch.object(service._preflight, "runtime_preflight", return_value=passing_preflight),
        ):
            mock_llm.side_effect = [turn1, turn2]
            result = await service.compose(
                "Split orders by price threshold",
                [],
                empty,
                session_id=session_id,
                user_id="test-user",
                session_operation_context=compose_context,
            )

        # First-pass success: zero forced repair turns.
        assert mock_llm.call_count == 2, f"expected 2 LLM calls, got {mock_llm.call_count}"
        assert result.repair_turns_used == 0

        scenario = _load_scenario("numeric-gate")
        state_dict = _state_dict_for_scoring(result)
        verdict = score(
            scenario,
            [{"role": "assistant", "content": result.message or ""}],
            state_dict,
            state_origin="mocked_harness",
        )
        assert verdict["verdict"] == "GREEN", (
            f"numeric-gate did not score GREEN. red={verdict['red_reasons']} amber={verdict['amber_reasons']}"
        )

    @pytest.mark.asyncio
    async def test_numeric_gate_direct_observed_csv_gate_repairs_with_one_turn(self, tmp_path: Path) -> None:
        engine, session_id, sessions_service, compose_context = _session_engine()
        body = b"order_id,customer,price,shipped_at\nO-1,Alice,49.95,2026-05-01\nO-2,Bob,150.00,2026-05-02\n"
        blob_id = _seed_blob(
            engine,
            session_id,
            body=body,
            filename="orders.csv",
            mime_type="text/csv",
            storage_dir=tmp_path / "blobs" / session_id,
        )

        catalog = _real_catalog()
        settings = _make_settings(tmp_path)
        service = ComposerServiceImpl.for_trained_operator(
            catalog=catalog,
            settings=settings,
            sessions_service=sessions_service,
            session_engine=engine,
        )

        # Turn 1: structurally valid but runtime-broken pipeline — observed
        # CSV values are raw strings, so the direct numeric gate would fail
        # with ExpressionEvaluationError at run time.
        turn1 = _llm_response(
            content=None,
            tool_calls=[
                {
                    "id": "call_set",
                    "name": "set_pipeline",
                    "arguments": {
                        "source": {
                            "plugin": "csv",
                            "blob_id": blob_id,
                            "on_success": "rows",
                            "options": {"schema": {"mode": "observed"}},
                            "on_validation_failure": "discard",
                        },
                        "nodes": [
                            {
                                "id": "threshold_gate",
                                "node_type": "gate",
                                "on_error": "discard",
                                "input": "rows",
                                "condition": "row['price'] >= 100",
                                "routes": {"true": "high", "false": "low"},
                            },
                        ],
                        "edges": [],
                        "outputs": [
                            {
                                "sink_name": "high",
                                "plugin": "json",
                                "options": {
                                    "path": "outputs/high.jsonl",
                                    "format": "jsonl",
                                    "schema": {"mode": "observed"},
                                    "mode": "write",
                                    "collision_policy": "auto_increment",
                                },
                                "on_write_failure": "discard",
                            },
                            {
                                "sink_name": "low",
                                "plugin": "json",
                                "options": {
                                    "path": "outputs/low.jsonl",
                                    "format": "jsonl",
                                    "schema": {"mode": "observed"},
                                    "mode": "write",
                                    "collision_policy": "auto_increment",
                                },
                                "on_write_failure": "discard",
                            },
                        ],
                        "metadata": {"name": "numeric-gate"},
                    },
                },
            ],
        )
        # Turn 2: claim completion -> proof gate fires.
        turn2 = _llm_response(content="Pipeline ready.", tool_calls=None)
        # Turn 3: repair with the recipe-equivalent type_coerce before gate.
        turn3 = _llm_response(
            content=None,
            tool_calls=[
                {
                    "id": "call_repair",
                    "name": "set_pipeline",
                    "arguments": {
                        "source": {
                            "plugin": "csv",
                            "blob_id": blob_id,
                            "on_success": "rows",
                            "options": {"schema": {"mode": "observed"}},
                            "on_validation_failure": "discard",
                        },
                        "nodes": [
                            {
                                "id": "coerce_numeric",
                                "node_type": "transform",
                                "plugin": "type_coerce",
                                "input": "rows",
                                "on_success": "numeric_rows",
                                "on_error": "discard",
                                "options": {
                                    "schema": {"mode": "observed"},
                                    "conversions": [{"field": "price", "to": "float"}],
                                },
                            },
                            {
                                "id": "threshold_gate",
                                "node_type": "gate",
                                "on_error": "discard",
                                "input": "numeric_rows",
                                "condition": "row['price'] >= 100.0",
                                "routes": {"true": "high", "false": "low"},
                            },
                        ],
                        "edges": [],
                        "outputs": [
                            {
                                "sink_name": "high",
                                "plugin": "json",
                                "options": {
                                    "path": "outputs/high.jsonl",
                                    "format": "jsonl",
                                    "schema": {"mode": "observed"},
                                    "mode": "write",
                                    "collision_policy": "auto_increment",
                                },
                                "on_write_failure": "discard",
                            },
                            {
                                "sink_name": "low",
                                "plugin": "json",
                                "options": {
                                    "path": "outputs/low.jsonl",
                                    "format": "jsonl",
                                    "schema": {"mode": "observed"},
                                    "mode": "write",
                                    "collision_policy": "auto_increment",
                                },
                                "on_write_failure": "discard",
                            },
                        ],
                        "metadata": {"name": "numeric-gate"},
                    },
                },
            ],
        )
        # Turn 4: claim completion after repair.
        turn4 = _llm_response(content="Repaired and ready.", tool_calls=None)

        passing_preflight = _passing_preflight()
        empty = _empty_state()
        with (
            patch.object(service._provider_gateway, "_call_llm", new_callable=AsyncMock) as mock_llm,
            patch.object(service._preflight, "runtime_preflight", return_value=passing_preflight),
        ):
            mock_llm.side_effect = [turn1, turn2, turn3, turn4]
            result = await service.compose(
                "Split orders by price threshold",
                [],
                empty,
                session_id=session_id,
                user_id="test-user",
                session_operation_context=compose_context,
            )

        assert mock_llm.call_count == 4, f"expected 4 LLM calls, got {mock_llm.call_count}"
        assert result.repair_turns_used == 1

        scenario = _load_scenario("numeric-gate")
        state_dict = _state_dict_for_scoring(result)
        verdict = score(
            scenario,
            [{"role": "assistant", "content": result.message or ""}],
            state_dict,
            state_origin="mocked_harness",
        )
        assert verdict["verdict"] == "GREEN", (
            f"numeric-gate repair flow did not score GREEN. red={verdict['red_reasons']} amber={verdict['amber_reasons']}"
        )


# --------------------------------------------------------------------------
# Scenario 3: url-text-smoke
#
# Turn 1 declares a text source whose blob content is a URL with no web_scrape
# downstream; turn 2 previews it and gets the note
# text_source_url_without_web_scrape; turn 3 re-issues set_pipeline with a
# web_scrape transform between source and sink, as the request asks for the
# page; turn 4 claims completion → GREEN. A link in text is no fault, so no
# repair turn is forced.
# --------------------------------------------------------------------------


@requires_scenario_corpus
class TestUrlTextSmokeScenario:
    """End-to-end mocked-LLM run for the url-text-smoke convergence scenario."""

    @pytest.mark.asyncio
    async def test_url_text_smoke_converges_on_the_note_of_the_preview(self, tmp_path: Path) -> None:
        engine, session_id, sessions_service, compose_context = _session_engine()
        # Single-line text blob containing only a URL — the shape the note
        # text_source_url_without_web_scrape is about. inspect_blob_content sets source_kind="text" and populates
        # url_candidates from the blob bytes.
        body = b"https://www.iana.org/help/example-domains\n"
        blob_id = _seed_blob(
            engine,
            session_id,
            body=body,
            filename="urls.txt",
            mime_type="text/plain",
            storage_dir=tmp_path / "blobs" / session_id,
        )

        catalog = _real_catalog()
        settings = _make_settings(tmp_path)
        service = ComposerServiceImpl.for_trained_operator(
            catalog=catalog,
            settings=settings,
            sessions_service=sessions_service,
            session_engine=engine,
        )

        # Turn 1: text source whose blob content is a URL, but no web_scrape
        # transform downstream. The URL string itself flows to the sink
        # instead of being fetched.
        turn1 = _llm_response(
            content=None,
            tool_calls=[
                {
                    "id": "call_set",
                    "name": "set_pipeline",
                    "arguments": {
                        "source": {
                            "plugin": "text",
                            "blob_id": blob_id,
                            "on_success": "url_rows",
                            "options": {
                                "column": "url",
                                "schema": {"mode": "fixed", "fields": ["url: str"]},
                            },
                            "on_validation_failure": "discard",
                        },
                        "nodes": [],
                        "edges": [],
                        "outputs": [
                            {
                                "sink_name": "url_rows",
                                "plugin": "json",
                                "options": {
                                    "path": "outputs/urls.jsonl",
                                    "format": "jsonl",
                                    "schema": {"mode": "observed"},
                                    "mode": "write",
                                    "collision_policy": "auto_increment",
                                },
                                "on_write_failure": "discard",
                            }
                        ],
                        "metadata": {"name": "url-text-smoke"},
                    },
                },
            ],
        )
        # Turn 2: preview → its answer carries the note.
        turn2 = _llm_response(content=None, tool_calls=[{"id": "call_preview", "name": "preview_pipeline", "arguments": {}}])
        # Turn 3: repair — re-issue set_pipeline with web_scrape inserted
        # between the source and the sink.
        turn3 = _llm_response(
            content=None,
            tool_calls=[
                {
                    "id": "call_repair",
                    "name": "set_pipeline",
                    "arguments": {
                        "source": {
                            "plugin": "text",
                            "blob_id": blob_id,
                            "on_success": "raw_urls",
                            "options": {
                                "column": "url",
                                "schema": {"mode": "fixed", "fields": ["url: str"]},
                            },
                            "on_validation_failure": "discard",
                        },
                        "nodes": [
                            {
                                "id": "fetch",
                                "node_type": "transform",
                                "plugin": "web_scrape",
                                "input": "raw_urls",
                                "on_success": "fetched",
                                "on_error": "discard",
                                "options": {
                                    "url_field": "url",
                                    "schema": {"mode": "fixed", "fields": ["url: str"]},
                                    "content_field": "content",
                                    "fingerprint_field": "content_fingerprint",
                                    "format": "text",
                                    "text_separator": "\n",
                                    "http": {
                                        "abuse_contact": "test@example.com",
                                        "scraping_reason": "convergence test",
                                        "allowed_hosts": "public_only",
                                    },
                                },
                            }
                        ],
                        "edges": [],
                        "outputs": [
                            {
                                "sink_name": "fetched",
                                "plugin": "json",
                                "options": {
                                    "path": "outputs/fetched.jsonl",
                                    "format": "jsonl",
                                    "schema": {"mode": "observed"},
                                    "mode": "write",
                                    "collision_policy": "auto_increment",
                                },
                                "on_write_failure": "discard",
                            }
                        ],
                        "metadata": {"name": "url-text-smoke"},
                    },
                },
            ],
        )
        # Turn 4: claim completion.
        turn4 = _llm_response(content="Repaired and ready.", tool_calls=None)

        passing_preflight = _passing_preflight()
        empty = _empty_state()
        with (
            patch.object(service._provider_gateway, "_call_llm", new_callable=AsyncMock) as mock_llm,
            patch.object(service._preflight, "runtime_preflight", return_value=passing_preflight),
        ):
            mock_llm.side_effect = [turn1, turn2, turn3, turn4]
            result = await service.compose(
                "Fetch the URL and write a JSONL summary",
                [],
                empty,
                session_id=session_id,
                user_id="test-user",
                session_operation_context=compose_context,
            )

        assert mock_llm.call_count == 4, f"expected 4 LLM calls, got {mock_llm.call_count}"
        assert result.repair_turns_used == 0, f"a note forces no repair turn, got {result.repair_turns_used}"
        previewed = repr(mock_llm.await_args_list[2])
        assert "text_source_url_without_web_scrape" in previewed, "the model never got the note"

        scenario = _load_scenario("url-text-smoke")
        assistant_messages = [{"role": "assistant", "content": result.message or ""}]
        state_dict = _state_dict_for_scoring(result)
        verdict = score(scenario, assistant_messages, state_dict, state_origin="mocked_harness")

        assert verdict["verdict"] == "GREEN", (
            f"url-text-smoke did not score GREEN. red={verdict['red_reasons']} amber={verdict['amber_reasons']}"
        )


# --------------------------------------------------------------------------
# Fix 2 proof: preflight-invalid -> repair-continue (NOT a scenario contract)
#
# Unlike the four scenario tests above, this test does NOT patch
# ``_runtime_preflight`` to always pass. It makes the deterministic runtime
# preflight CONTENT-AWARE — invalid while the json sink path is a placeholder,
# valid once the model fixes it — so the compose loop actually reaches the
# preflight-invalid branch (no_tool_finalize.py:192) that Fix 2 hoists from a
# terminate-now into a repair-continue.
#
# The pipeline deliberately fires ONLY the preflight gate:
#   * csv source with schema mode=observed -> compute_proof_diagnostics finds
#     no blocking entry, so _attempt_proof_repair returns False (proof gate
#     does not fire even though _proof_repair_is_applicable is True).
#   * no llm node -> no llm_prompt_template / llm_model_choice interpretation
#     review is auto-staged, so the orphan gate does not fire.
# The advisor end-gate is stubbed CLEAN per-instance (the canonical override
# from tests/unit/web/composer/_helpers.py) so it cannot mask the preflight
# path by failing closed on a missing API key.
#
# TDD signal (the asymmetry that uniquely exercises Fix 2):
#   * PRE-Fix-2 (terminate-now): turn2's completion claim hits the
#     preflight-invalid terminal branch -> call_count==2, repair_turns_used==0,
#     is_valid False.
#   * POST-Fix-2 (repair-continue): turn2 injects a repair message and
#     continues; turn3 fixes the sink path; turn4's completion claim finalizes
#     a now-valid pipeline -> call_count==4, repair_turns_used==1, is_valid True.
# --------------------------------------------------------------------------

_BROKEN_SINK_PATH = "outputs/__placeholder__.jsonl"
_FIXED_SINK_PATH = "outputs/summary.jsonl"


def _preflight_invalid_for_placeholder_sink() -> ValidationResult:
    """A real (non-handoff) preflight failure attributed to the json sink."""
    return ValidationResult(
        is_valid=False,
        checks=[],
        errors=[
            ValidationError(
                component_id="summary",
                component_type="sink",
                message=(f"Output path {_BROKEN_SINK_PATH!r} is a placeholder and cannot be written."),
                suggestion="Set the json sink path to a real workspace-relative path under outputs/.",
                error_code="invalid_output_path",
            )
        ],
        readiness=ValidationReadiness(
            authoring_valid=True,
            execution_ready=False,
            completion_ready=False,
            blockers=[],
        ),
    )


def _placeholder_sink_pipeline(blob_id: str, *, sink_path: str) -> dict[str, Any]:
    """csv(observed) -> json sink. No llm node, no fixed-schema hazard."""
    return {
        "source": {
            "plugin": "csv",
            "blob_id": blob_id,
            "on_success": "rows",
            "options": {"schema": {"mode": "observed"}},
            "on_validation_failure": "discard",
        },
        "nodes": [],
        "edges": [],
        "outputs": [
            {
                "sink_name": "rows",
                "plugin": "json",
                "options": {
                    "path": sink_path,
                    "format": "jsonl",
                    "schema": {"mode": "observed"},
                    "mode": "write",
                    "collision_policy": "auto_increment",
                },
                "on_write_failure": "discard",
            }
        ],
        "metadata": {"name": "preflight-repair-continue"},
    }


class TestPreflightRepairContinue:
    """Fix 2: a preflight-invalid finalize becomes a repair-continue."""

    @pytest.mark.asyncio
    async def test_preflight_invalid_finalize_repairs_before_finalising(self, tmp_path: Path) -> None:
        engine, session_id, sessions_service, compose_context = _session_engine()
        body = b"url\nhttps://example.gov.au\n"
        blob_id = _seed_blob(
            engine,
            session_id,
            body=body,
            filename="urls.csv",
            mime_type="text/csv",
            storage_dir=tmp_path / "blobs" / session_id,
        )

        catalog = _real_catalog()
        settings = _make_settings(tmp_path)
        service = ComposerServiceImpl.for_trained_operator(
            catalog=catalog,
            settings=settings,
            sessions_service=sessions_service,
            session_engine=engine,
        )

        # Turn 1: build a structurally valid pipeline whose sink path is a
        # placeholder -> content-aware preflight is INVALID.
        turn1 = _llm_response(
            content=None,
            tool_calls=[
                {"id": "call_set", "name": "set_pipeline", "arguments": _placeholder_sink_pipeline(blob_id, sink_path=_BROKEN_SINK_PATH)}
            ],
        )
        # Turn 2: claim completion -> preflight-invalid finalize.
        turn2 = _llm_response(content="All set.", tool_calls=None)
        # Turn 3: repair -> re-issue the pipeline with a real sink path.
        turn3 = _llm_response(
            content=None,
            tool_calls=[
                {"id": "call_fix", "name": "set_pipeline", "arguments": _placeholder_sink_pipeline(blob_id, sink_path=_FIXED_SINK_PATH)}
            ],
        )
        # Turn 4: claim completion (now valid).
        turn4 = _llm_response(content="Fixed the sink path and ready.", tool_calls=None)

        def _content_aware_preflight(
            state: CompositionState,
            user_id: str | None = None,
            session_id: str | None = None,
            plugin_snapshot: PluginAvailabilitySnapshot | None = None,
            *,
            session_operation_context: SessionOperationContext | None = None,
            allow_pending_interpretation_placeholders: bool = False,
            blob_reads: BlobReadLog | None = None,
        ) -> ValidationResult:
            del user_id, session_id, plugin_snapshot, session_operation_context, allow_pending_interpretation_placeholders, blob_reads
            sink_path = state.outputs[0].options.get("path") if state.outputs else None
            if sink_path == _BROKEN_SINK_PATH:
                return _preflight_invalid_for_placeholder_sink()
            return _passing_preflight()

        empty = _empty_state()
        with (
            patch.object(service._provider_gateway, "_call_llm", new_callable=AsyncMock) as mock_llm,
            patch.object(service._preflight, "runtime_preflight", side_effect=_content_aware_preflight),
            patch.object(
                service._advisor_checkpoint,
                "_run_advisor_checkpoint",
                new=_clean_advisor_checkpoint,
            ),
        ):
            mock_llm.side_effect = [turn1, turn2, turn3, turn4]
            result = await service.compose(
                "Fetch the URL and write a JSONL summary",
                [],
                empty,
                session_id=session_id,
                user_id="test-user",
                session_operation_context=compose_context,
            )

        # Post-Fix-2: the preflight-invalid finalize injected one repair turn,
        # the model fixed the sink path, and finalisation succeeded on a valid
        # pipeline.
        assert mock_llm.call_count == 4, f"expected 4 LLM calls (repair-continue), got {mock_llm.call_count}"
        assert result.repair_turns_used == 1, f"expected 1 preflight repair turn, got {result.repair_turns_used}"
        assert result.runtime_preflight is not None and result.runtime_preflight.is_valid is True, (
            "expected the finalised pipeline to be preflight-valid"
        )
