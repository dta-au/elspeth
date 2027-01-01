"""Tests for ReadinessService."""

from __future__ import annotations

import asyncio
import hashlib
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any, get_args
from uuid import UUID

import pytest
from sqlalchemy import update
from sqlalchemy.pool import StaticPool

from elspeth.contracts.composer_interpretation import (
    InterpretationChoice,
    InterpretationEventRecord,
    InterpretationKind,
    InterpretationSource,
    InterpretationSurfaceOrigin,
)
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.secrets import SecretInventoryItem
from elspeth.contracts.session_operation import SessionOperationContext, SessionOperationKind
from elspeth.web.audit_readiness.models import ReadinessRow
from elspeth.web.audit_readiness.service import RETENTION_ROW_DETAIL, RETENTION_ROW_SUMMARY, ReadinessService
from elspeth.web.composer.state import (
    CompositionState,
    NodeSpec,
    NodeType,
    OutputSpec,
    PipelineMetadata,
    SourceSpec,
)
from elspeth.web.coordination import repository as coordination_repository
from elspeth.web.coordination.sqlite_authority import SQLiteLocalSessionOperationAuthority
from elspeth.web.dependencies import create_catalog_service
from elspeth.web.execution.schemas import (
    ValidationCheck,
    ValidationError,
    ValidationReadiness,
    ValidationReadinessBlocker,
    ValidationResult,
)
from elspeth.web.sessions.engine import create_session_engine
from elspeth.web.sessions.models import composer_tool_effect_receipts_table
from elspeth.web.sessions.schema import initialize_session_schema
from tests.fixtures import composer_operation_store
from tests.fixtures.identities import ensure_test_identity
from tests.helpers.composer_effect_receipts import seed_create_effect_receipts
from tests.helpers.session_fences import fenced_operation_context

_TEST_SESSION_ID = UUID("11111111-1111-1111-1111-111111111111")
_session_operation_context: SessionOperationContext | None = None
operation_store = composer_operation_store.operation_store


def _blob_read_context() -> SessionOperationContext:
    if _session_operation_context is None:
        raise RuntimeError("live session-operation context fixture is not active")
    return _session_operation_context


@pytest.fixture(autouse=True)
def _live_blob_read_context(monkeypatch: pytest.MonkeyPatch):
    """Acquire the exact context used by every readiness behaviour test."""
    global _session_operation_context
    engine = create_session_engine(
        "sqlite:///:memory:",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    initialize_session_schema(engine)
    with engine.begin() as conn:
        ensure_test_identity(conn, identity_id="alice")
    authority = SQLiteLocalSessionOperationAuthority(engine)
    monkeypatch.setattr(coordination_repository, "_new_session_id", lambda: _TEST_SESSION_ID)
    created = authority.create_session_with_initial_fence(
        user_id="alice",
        title="Readiness context",
        auth_provider_type="local",
        owner_instance_id="readiness-test",
        lease_seconds=30,
    )
    assert created.id == _TEST_SESSION_ID
    context = authority.acquire(
        session_id=created.id,
        operation_kind=SessionOperationKind.BLOB_READ,
        owner_instance_id="readiness-test",
        lease_seconds=30,
    )
    _session_operation_context = context
    try:
        yield
    finally:
        _session_operation_context = None
        authority.release(context)
        engine.dispose()


# ── Test factories ────────────────────────────────────────────────────────────
# Co-located here; if this conftest grows, extract to
# tests/integration/web/audit_readiness/conftest.py.
#
# NodeSpec has 13 required fields + 3 defaulted (trigger, output_mode,
# expected_output_count). OutputSpec has 4 required fields (name, plugin,
# options, on_write_failure — all required, no defaults).
# These factories cover ALL required kwargs so tests never TypeError at
# construction time (review B1, B2).
#
# Cross-reference: the identical factories must be used in test_explain.py
# and in any other test module that constructs NodeSpec/OutputSpec inline.


def make_node_spec(
    nid: str,
    plugin: str | None,
    *,
    input: str = "src_out",
    on_success: str | None = "out",
    node_type: str = "transform",
) -> NodeSpec:
    """Factory for NodeSpec covering all 13 required fields.

    Gates declare a failure route even when only their topology matters.
    """
    return NodeSpec(
        id=nid,
        node_type=node_type,
        plugin=plugin,
        input=input,
        on_success=on_success,
        on_error="discard" if node_type == "gate" else None,
        options={},
        condition=None,
        routes=None,
        fork_to=None,
        branches=None,
        policy=None,
        merge=None,
    )


def make_output_spec(name: str, plugin: str) -> OutputSpec:
    """Factory for OutputSpec covering all 4 required fields.

    on_write_failure defaults to "discard" — the canonical safe choice.
    """
    return OutputSpec(name=name, plugin=plugin, options={}, on_write_failure="discard")


def _state(*, source_plugin="csv", transforms=(), sinks=(("out", "csv"),)):
    src = (
        SourceSpec(
            plugin=source_plugin,
            on_success="src_out",
            options={},
            on_validation_failure="quarantine",
        )
        if source_plugin is not None
        else None
    )
    nodes = tuple(
        make_node_spec(
            nid,
            plg,
            input="src_out" if i == 0 else f"t{i - 1}_out",
            on_success=f"t{i}_out",
        )
        for i, (nid, plg) in enumerate(transforms)
    )
    outputs = tuple(make_output_spec(n, p) for n, p in sinks)
    return CompositionState(
        source=src,
        nodes=nodes,
        edges=(),
        outputs=outputs,
        metadata=PipelineMetadata(name="t", description=""),
        version=1,
    )


# Deterministic UUID for the test composition-state-id. The
# llm_interpretations row uses this to scope event lookups; tests that
# construct InterpretationEventRecord instances must pin the same value
# so the row builder sees them.
_TEST_COMPOSITION_STATE_ID = UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa")


class _AsyncCallRecorder:
    def __init__(self, return_value: Any = None, side_effect: BaseException | None = None) -> None:
        self.return_value = return_value
        self.side_effect = side_effect
        self.calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    async def __call__(self, *args: Any, **kwargs: Any) -> Any:
        self.calls.append((args, kwargs))
        if self.side_effect is not None:
            raise self.side_effect
        return self.return_value

    def assert_awaited_once_with(self, *args: Any, **kwargs: Any) -> None:
        assert self.calls == [(args, kwargs)]

    def assert_not_awaited(self) -> None:
        assert self.calls == []


class _CallRecorder:
    def __init__(self, return_value: Any = None) -> None:
        self.return_value = return_value
        self.calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        self.calls.append((args, kwargs))
        return self.return_value


class _ExecutionServiceDouble:
    def __init__(self, validation_result: ValidationResult) -> None:
        self.validate = _AsyncCallRecorder(side_effect=AssertionError("ReadinessService must validate the already-read state"))
        self.validate_state = _AsyncCallRecorder(return_value=validation_result)


class _ScopedSecretResolverDouble:
    def __init__(self, inventory: tuple[SecretInventoryItem, ...] | list[SecretInventoryItem]) -> None:
        self.list_refs = _CallRecorder(return_value=list(inventory))


def _ready_readiness() -> ValidationReadiness:
    return ValidationReadiness(authoring_valid=True, execution_ready=True, completion_ready=True, blockers=[])


def _blocked_readiness() -> ValidationReadiness:
    return ValidationReadiness(authoring_valid=False, execution_ready=False, completion_ready=False, blockers=[])


class _InterpretationEventRecordsDispatch:
    """Async recorder that filters a fixed event list per call args.

    The ReadinessService issues two reads:
      (a) opt-out probe — sources=(AUTO_INTERPRETED_OPT_OUT,), composition_state_id=None
      (b) scoped events — no sources filter, composition_state_id=<current>

    ``events_by_source_and_state`` is a mapping ``{"opt_out": [...],
    "scoped": [...]}`` describing what each read should return. The
    dispatch routes by the ``sources`` kwarg (if AUTO_INTERPRETED_OPT_OUT
    is in the filter, route to the opt-out bucket; otherwise to scoped).
    A history bucket exercises state and approval ID selection across drafts.
    """

    def __init__(self, events_by_source_and_state: dict[str, list[InterpretationEventRecord]]) -> None:
        self.events_by_source_and_state = events_by_source_and_state
        self.calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    async def __call__(
        self,
        _session_id,
        *,
        status="all",
        composition_state_id=None,
        or_resolved_event_ids=(),
        sources=None,
        published_only=False,
    ) -> list[InterpretationEventRecord]:
        self.calls.append(
            (
                (_session_id,),
                {"status": status, "composition_state_id": composition_state_id, "sources": sources, "published_only": published_only},
            )
        )
        if sources is not None and InterpretationSource.AUTO_INTERPRETED_OPT_OUT in sources:
            return list(self.events_by_source_and_state.get("opt_out", []))
        if "history" in self.events_by_source_and_state:
            return [
                event
                for event in self.events_by_source_and_state["history"]
                if (status != "pending" or event.choice is InterpretationChoice.PENDING)
                and (
                    composition_state_id is None
                    or event.composition_state_id == composition_state_id
                    or (
                        str(event.id) in or_resolved_event_ids
                        and event.choice in (InterpretationChoice.ACCEPTED_AS_DRAFTED, InterpretationChoice.AMENDED)
                    )
                )
            ]
        return list(self.events_by_source_and_state.get("scoped", []))

    def assert_not_called(self) -> None:
        assert self.calls == []


class _SessionServiceDouble:
    def __init__(self, record: Any, events_by_source_and_state: dict[str, list[InterpretationEventRecord]] | None = None) -> None:
        self.get_current_state = _AsyncCallRecorder(return_value=record)
        self.list_interpretation_events = _InterpretationEventRecordsDispatch(events_by_source_and_state or {})
        self.unsettled_effect_receipts = _AsyncCallRecorder(return_value=())


def _make_session_service(events_by_source_and_state=None, composer_meta=None):
    record = type("CompositionStateRecordDouble", (), {})()
    # record.id is read by ReadinessService.compute_snapshot as a UUID
    # (CompositionStateRecord.id — protocol.py:369). Pin a deterministic
    # value so test events bound to this id are correctly scoped.
    record.id = _TEST_COMPOSITION_STATE_ID
    # record.composer_meta feeds parse_completion_gates — Tier-1 direct
    # attribute access in compute_snapshot, so the double must carry it.
    record.composer_meta = composer_meta
    return _SessionServiceDouble(record, events_by_source_and_state or {})


def _make_service(state, validation_result, inventory=(), interpretation_events=None):
    exec_svc = _ExecutionServiceDouble(validation_result)
    sess_svc = _make_session_service(interpretation_events)
    # Use scoped_secret_resolver mock (list_refs(user_id) only — no auth_provider_type).
    # Matches app.py:470 precedent and the _SecretServiceLike Protocol (fix C4).
    scoped_resolver = _ScopedSecretResolverDouble(inventory)
    return ReadinessService(
        execution_service=exec_svc,
        session_service=sess_svc,
        scoped_secret_resolver=scoped_resolver,
        state_from_record=lambda _record: state,
    )


def _make_service_with_execution_service(state, exec_svc, inventory=()):
    sess_svc = _make_session_service()
    scoped_resolver = _ScopedSecretResolverDouble(inventory)
    return ReadinessService(
        execution_service=exec_svc,
        session_service=sess_svc,
        scoped_secret_resolver=scoped_resolver,
        state_from_record=lambda _record: state,
    )


_UNSET: object = object()


def _make_event(
    *,
    choice: InterpretationChoice,
    kind: InterpretationKind = InterpretationKind.VAGUE_TERM,
    interpretation_source: InterpretationSource = InterpretationSource.USER_APPROVED,
    affected_node_id: str | None = "llm_node",
    user_term: str | None = "cool",
    composition_state_id: UUID | None = _TEST_COMPOSITION_STATE_ID,
    event_id: UUID | None = None,
    runtime_model_identifier_at_resolve: str | None | object = _UNSET,
    runtime_model_version_at_resolve: str | None | object = _UNSET,
) -> InterpretationEventRecord:
    """Build a minimally-populated InterpretationEventRecord for tests.

    Field-population rules mirror the source-conditional CHECK
    constraints documented in ``contracts/composer_interpretation.py``:

      * USER_APPROVED + PENDING: surface fields populated; resolution
        fields (accepted_value, arguments_hash, resolved_at) are NULL.
      * USER_APPROVED + ACCEPTED_AS_DRAFTED/AMENDED: resolution fields
        populated.
      * AUTO_INTERPRETED_OPT_OUT: all surface and provenance fields
        NULL; choice is OPTED_OUT.
      * AUTO_INTERPRETED_NO_SURFACES: surface fields NULL; provenance
        fields populated; choice is OPTED_OUT (semantic, not session-
        wide opt-out).
    """
    now = datetime(2026, 5, 18, 12, 0, tzinfo=UTC)
    if interpretation_source is InterpretationSource.AUTO_INTERPRETED_OPT_OUT:
        return InterpretationEventRecord(
            id=event_id if event_id is not None else UUID("00000000-0000-0000-0000-000000000001"),
            session_id=UUID("11111111-1111-1111-1111-111111111111"),
            composition_state_id=None,
            affected_node_id=None,
            tool_call_id=None,
            user_term=None,
            kind=None,
            llm_draft=None,
            accepted_value=None,
            choice=InterpretationChoice.OPTED_OUT,
            created_at=now,
            resolved_at=now,
            actor="alice",
            model_identifier=None,
            model_version=None,
            provider=None,
            composer_skill_hash=None,
            arguments_hash=None,
            hash_domain_version=None,
            interpretation_source=interpretation_source,
            surface_origin=None,
            runtime_model_identifier_at_resolve=None,
            runtime_model_version_at_resolve=None,
            approved_prompt_artifact_hash=None,
        )
    if interpretation_source is InterpretationSource.AUTO_INTERPRETED_NO_SURFACES:
        return InterpretationEventRecord(
            id=event_id if event_id is not None else UUID("00000000-0000-0000-0000-000000000002"),
            session_id=UUID("11111111-1111-1111-1111-111111111111"),
            composition_state_id=None,
            affected_node_id=None,
            tool_call_id="call_rate_capped",
            user_term=None,
            kind=InterpretationKind.VAGUE_TERM,
            llm_draft=None,
            accepted_value=None,
            choice=InterpretationChoice.OPTED_OUT,
            created_at=now,
            resolved_at=now,
            actor="alice",
            model_identifier="anthropic/claude-opus-4-7",
            model_version="2026-01-01",
            provider="anthropic",
            composer_skill_hash="0" * 64,
            arguments_hash=None,
            hash_domain_version=None,
            interpretation_source=interpretation_source,
            surface_origin=None,
            runtime_model_identifier_at_resolve=None,
            runtime_model_version_at_resolve=None,
            approved_prompt_artifact_hash=None,
        )
    # USER_APPROVED row
    resolved = choice is not InterpretationChoice.PENDING
    return InterpretationEventRecord(
        id=event_id if event_id is not None else UUID("00000000-0000-0000-0000-000000000003"),
        session_id=UUID("11111111-1111-1111-1111-111111111111"),
        composition_state_id=composition_state_id,
        affected_node_id=affected_node_id,
        tool_call_id="tc_1",
        user_term=user_term,
        kind=kind,
        llm_draft="something cool",
        accepted_value="something cool" if resolved else None,
        choice=choice,
        created_at=now,
        resolved_at=now if resolved else None,
        actor="alice",
        model_identifier="anthropic/claude-opus-4-7",
        model_version="2026-01-01",
        provider="anthropic",
        composer_skill_hash="0" * 64,
        arguments_hash="a" * 64 if resolved else None,
        hash_domain_version="v1" if resolved else None,
        interpretation_source=interpretation_source,
        surface_origin=InterpretationSurfaceOrigin.COMPOSER_LLM,
        runtime_model_identifier_at_resolve=(
            ("anthropic/claude-opus-4-7" if resolved else None)
            if runtime_model_identifier_at_resolve is _UNSET
            else runtime_model_identifier_at_resolve  # type: ignore[return-value]
        ),
        runtime_model_version_at_resolve=(
            ("2026-01-01" if resolved else None) if runtime_model_version_at_resolve is _UNSET else runtime_model_version_at_resolve  # type: ignore[return-value]
        ),
        approved_prompt_artifact_hash="b" * 64 if resolved else None,
    )


def _row(snap, row_id):
    matches = [r for r in snap.rows if r.id == row_id]
    if not matches:
        raise AssertionError(f"row {row_id!r} not in snapshot")
    return matches[0]


def _policy_readiness_snapshot(
    *,
    tutorial_profile: str | None,
    profile_usable: bool = True,
    required_prompt_shield: bool = False,
    declare_optional_plugin: bool = False,
    optional_plugin_reason=None,
    required_content_safety: bool = False,
    select_content_safety: bool = True,
    llm_alias_entry: bool = True,
):
    """Project one plugin-policy readiness snapshot over controlled inputs.

    The keyword flags exist to reach branches the default fixture cannot:
    ``declare_optional_plugin`` puts a plugin in ``policy.configured_optional``
    and ``optional_plugin_reason`` gives it a reason in
    ``snapshot.unavailable`` (``None`` leaves it available),
    ``select_content_safety=False`` drops a capability out of
    ``snapshot.selected`` entirely, and ``llm_alias_entry=False`` omits the
    LLM's row from ``usable_profile_aliases`` rather than giving it an empty
    alias tuple.  Each of those is a distinct absent-input case that readiness
    must report on rather than default past.
    """
    from elspeth.contracts.plugin_capabilities import ControlMode, PluginCapability
    from elspeth.plugins.infrastructure.manager import get_shared_plugin_manager
    from elspeth.web.audit_readiness.service import build_plugin_policy_readiness
    from elspeth.web.config import WebSettings
    from elspeth.web.plugin_policy.compiler import compile_web_plugin_policy
    from elspeth.web.plugin_policy.models import (
        PluginAvailability,
        PluginAvailabilitySnapshot,
        PluginId,
        WebPluginPolicy,
    )
    from elspeth.web.plugin_policy.profiles import RuntimeWebPluginConfig

    settings = WebSettings.model_validate(
        {
            "composer_max_composition_turns": 4,
            "composer_context_max_prompt_tokens": 200_000,
            "composer_max_discovery_turns": 4,
            "composer_timeout_seconds": 60,
            "composer_rate_limit_per_minute": 20,
            "shareable_link_signing_key": b"0123456789abcdef0123456789abcdef",
        }
    )
    policy = compile_web_plugin_policy(
        registry=get_shared_plugin_manager(),
        settings=RuntimeWebPluginConfig.from_settings(settings),
    )
    llm_id = PluginId("transform", "llm")
    shield_id = PluginId("transform", "azure_prompt_shield")
    optional_id = PluginId("transform", "reference_join")
    if declare_optional_plugin:
        # The deployment's compiled allowlist is empty, so re-compile the same
        # policy with one optional plugin declared; ``create`` re-derives
        # ``authorized`` and the policy hash from it.
        policy = WebPluginPolicy.create(
            required=policy.required,
            configured_optional=frozenset({optional_id}),
            preferences=policy.preferences,
            control_modes=policy.control_modes,
            plugin_code_identities=policy.plugin_code_identities,
        )
    available = set(policy.authorized)
    if required_prompt_shield:
        available.add(shield_id)
    selected = [(PluginCapability.LLM, llm_id), (PluginCapability.PROMPT_SHIELD, shield_id if required_prompt_shield else None)]
    if select_content_safety:
        selected.append((PluginCapability.CONTENT_SAFETY, None))
    snapshot = PluginAvailabilitySnapshot.create(
        policy_hash=policy.policy_hash,
        principal_scope="local:alice",
        available=frozenset(available),
        unavailable=(() if optional_plugin_reason is None else (PluginAvailability(optional_id, optional_plugin_reason),)),
        selected=tuple(selected),
        usable_profile_aliases=(((llm_id, ("tutorial",) if profile_usable else ()),) if llm_alias_entry else ()),
        selected_profile_aliases=((llm_id, "tutorial" if profile_usable else None),),
        binding_generation_fingerprint="a" * 64,
        control_modes=(
            (PluginCapability.PROMPT_SHIELD, ControlMode.REQUIRED if required_prompt_shield else ControlMode.RECOMMEND),
            (PluginCapability.CONTENT_SAFETY, ControlMode.REQUIRED if required_content_safety else ControlMode.RECOMMEND),
        ),
    )
    tutorial_state = _state(
        source_plugin="json",
        transforms=(("fetch", "web_scrape"), ("summarise", "llm"), ("minimise", "field_mapper")),
        sinks=(("out", "json"),),
    )
    return build_plugin_policy_readiness(
        policy=policy,
        snapshot=snapshot,
        tutorial_profile=tutorial_profile,
        tutorial_state=tutorial_state,
        profile_registry=None,
        catalog=create_catalog_service(),
    )


def test_plugin_policy_readiness_has_separate_bounded_rows() -> None:
    readiness = _policy_readiness_snapshot(tutorial_profile="tutorial")

    assert tuple(row.id for row in readiness.rows) == (
        "policy_compilation",
        "required_core",
        "local_capability_configuration",
        "live_health",
        "tutorial_profile",
        "tutorial_required_control_coverage",
    )
    assert readiness.tutorial_ready is True


def test_missing_tutorial_profile_is_unhealthy_without_invalidating_core() -> None:
    readiness = _policy_readiness_snapshot(tutorial_profile=None)

    rows = {row.id: row for row in readiness.rows}
    assert rows["policy_compilation"].status == "ok"
    assert rows["required_core"].status == "ok"
    assert rows["tutorial_profile"].status == "error"
    assert readiness.tutorial_ready is False


def test_tutorial_profile_requires_principal_credential_readiness() -> None:
    readiness = _policy_readiness_snapshot(tutorial_profile="tutorial", profile_usable=False)

    rows = {row.id: row for row in readiness.rows}
    assert rows["tutorial_profile"].status == "error"
    assert readiness.tutorial_ready is False


def test_tutorial_required_control_coverage_uses_policy_validator() -> None:
    readiness = _policy_readiness_snapshot(
        tutorial_profile="tutorial",
        required_prompt_shield=True,
    )

    rows = {row.id: row for row in readiness.rows}
    assert rows["tutorial_required_control_coverage"].status == "error"
    assert "required" in rows["tutorial_required_control_coverage"].summary.lower()
    assert readiness.tutorial_ready is False


def test_optional_plugin_absent_from_the_unavailable_index_is_reported_available() -> None:
    """Absence from ``snapshot.unavailable`` is a positive availability fact.

    ``snapshot.unavailable`` enumerates every plugin this principal cannot
    use, so a configured-optional plugin missing from it is available.  The
    row must say so rather than treating the miss as unknown.
    """
    readiness = _policy_readiness_snapshot(tutorial_profile="tutorial", declare_optional_plugin=True)

    local_row = _row(readiness, "local_capability_configuration")
    assert local_row.status == "ok"
    assert local_row.summary == "Enabled capability configuration is available"


def test_locally_repairable_unavailable_reason_faults_capability_configuration() -> None:
    from elspeth.web.plugin_policy.models import PluginUnavailableReason

    readiness = _policy_readiness_snapshot(
        tutorial_profile="tutorial",
        declare_optional_plugin=True,
        optional_plugin_reason=PluginUnavailableReason.NOT_INSTALLED,
    )

    local_row = _row(readiness, "local_capability_configuration")
    assert local_row.status == "error"
    assert "transform:reference_join" in (local_row.detail or "")
    assert readiness.tutorial_ready is False


def test_unavailable_for_a_non_local_reason_leaves_capability_configuration_ok() -> None:
    """Only locally repairable reasons fault the local-configuration row.

    A plugin present in the unavailable index for an authorization reason is
    not a local misconfiguration, so this row stays ok while the plugin stays
    unusable.  The membership read keeps that distinction visible; a defaulted
    read collapsed it into the same miss as "not in the index at all".
    """
    from elspeth.web.plugin_policy.models import PluginUnavailableReason

    readiness = _policy_readiness_snapshot(
        tutorial_profile="tutorial",
        declare_optional_plugin=True,
        optional_plugin_reason=PluginUnavailableReason.NOT_AUTHORIZED,
    )

    assert _row(readiness, "local_capability_configuration").status == "ok"


def test_required_control_missing_from_the_selection_reports_not_ready() -> None:
    """A REQUIRED capability with no ``selected`` entry has no implementation."""
    readiness = _policy_readiness_snapshot(
        tutorial_profile="tutorial",
        required_content_safety=True,
        select_content_safety=False,
    )

    local_row = _row(readiness, "local_capability_configuration")
    assert local_row.status == "error"
    assert "content_safety" in (local_row.detail or "")
    assert readiness.tutorial_ready is False


def test_required_control_selected_as_none_reports_not_ready() -> None:
    """An explicit ``None`` selection is unimplemented, like an absent entry."""
    readiness = _policy_readiness_snapshot(
        tutorial_profile="tutorial",
        required_content_safety=True,
        select_content_safety=True,
    )

    local_row = _row(readiness, "local_capability_configuration")
    assert local_row.status == "error"
    assert "content_safety" in (local_row.detail or "")
    assert readiness.tutorial_ready is False


def test_llm_with_no_usable_alias_entry_is_not_credential_ready() -> None:
    """An LLM absent from ``usable_profile_aliases`` has no ready profile.

    Distinct from the empty-alias-tuple case: here the plugin has no row in
    the alias index at all, and readiness must still refuse the tutorial
    profile instead of defaulting to a value it could match against.
    """
    readiness = _policy_readiness_snapshot(tutorial_profile="tutorial", llm_alias_entry=False)

    profile_row = _row(readiness, "tutorial_profile")
    assert profile_row.status == "error"
    assert profile_row.summary == "Tutorial LLM profile is not credential-ready"
    assert readiness.tutorial_ready is False


_OK = ValidationResult(is_valid=True, checks=[], errors=[], readiness=_ready_readiness(), semantic_contracts=[])


def test_validation_row_ok_when_no_errors():
    svc = _make_service(_state(transforms=(("t", "passthrough"),)), _OK)
    snap = asyncio.run(
        svc.compute_snapshot(
            session_id=UUID("11111111-1111-1111-1111-111111111111"),
            user_id="alice",
            session_operation_context=_blob_read_context(),
        )
    )
    assert _row(snap, "validation").status == "ok"


def test_validation_row_warns_when_advisor_completion_is_pending():
    persisted_detail = "private persisted advisor response"
    result = ValidationResult(
        is_valid=True,
        checks=[
            ValidationCheck(
                name="advisor_signoff",
                passed=False,
                detail=persisted_detail,
                affected_nodes=(),
                outcome_code=None,
            )
        ],
        errors=[],
        readiness=ValidationReadiness(
            authoring_valid=True,
            execution_ready=True,
            completion_ready=False,
            blockers=[
                ValidationReadinessBlocker(
                    suggestion=None,
                    note=None,
                    code="advisor_signoff_blocked",
                    component_id="pipeline",
                    component_type="pipeline",
                    detail=persisted_detail,
                )
            ],
        ),
    )
    svc = _make_service(_state(transforms=(("t", "passthrough"),)), result)

    snap = asyncio.run(
        svc.compute_snapshot(
            session_id=UUID("11111111-1111-1111-1111-111111111111"),
            user_id="alice",
            session_operation_context=_blob_read_context(),
        )
    )

    row = _row(snap, "validation")
    assert row.status == "warning"
    assert row.summary == "Completion advisory review pending"
    assert row.detail == ("This pipeline can run, but Composer completion is withheld until the evidence-scoped advisor review clears.")
    assert persisted_detail not in (row.detail or "")
    assert result.readiness.execution_ready is True


def test_compute_snapshot_populates_utc_checked_at():
    svc = _make_service(_state(transforms=(("t", "passthrough"),)), _OK)
    before = datetime.now(UTC)
    snap = asyncio.run(
        svc.compute_snapshot(
            session_id=UUID("11111111-1111-1111-1111-111111111111"),
            user_id="alice",
            session_operation_context=_blob_read_context(),
        )
    )
    after = datetime.now(UTC)

    assert before <= snap.checked_at <= after
    assert snap.checked_at.tzinfo is UTC


def _readiness_with_receipts(sessions):
    session_reader = _make_session_service()
    session_reader.unsettled_effect_receipts = sessions.unsettled_effect_receipts
    return ReadinessService(
        execution_service=_ExecutionServiceDouble(_OK),
        session_service=session_reader,
        scoped_secret_resolver=_ScopedSecretResolverDouble(()),
        state_from_record=lambda _record: _state(transforms=(("t", "passthrough"),)),
    )


@pytest.mark.asyncio
async def test_receipt_readiness_counts_are_owner_scoped_and_distinct(operation_store) -> None:
    engine, _repository, _authority, sessions, session_id = operation_store
    svc = _readiness_with_receipts(sessions)
    with fenced_operation_context(engine, session_id) as context:
        await seed_create_effect_receipts(sessions, context, {"missing": None, "partial": False})
        compose = await svc.compute_snapshot(session_id=session_id, user_id="alice", session_operation_context=context)
    assert "composer_effect_receipts" not in compose.model_dump()

    with fenced_operation_context(engine, session_id, operation_kind=SessionOperationKind.BLOB_READ) as context:
        blob_read = await svc.compute_snapshot(session_id=session_id, user_id="alice", session_operation_context=context)
    assert blob_read.model_dump()["composer_effect_receipts"] == {"missing_evidence": 1, "audited_partial": 1}

    with fenced_operation_context(engine, session_id) as context:
        await seed_create_effect_receipts(sessions, context, {"second-partial": False})
    with fenced_operation_context(engine, session_id, operation_kind=SessionOperationKind.BLOB_READ) as context:
        blob_read = await svc.compute_snapshot(session_id=session_id, user_id="alice", session_operation_context=context)
    assert blob_read.model_dump()["composer_effect_receipts"] == {"missing_evidence": 1, "audited_partial": 2}


@pytest.mark.asyncio
async def test_receipt_readiness_refuses_corrupt_selected_snapshot(operation_store) -> None:
    engine, _repository, _authority, sessions, session_id = operation_store
    svc = _readiness_with_receipts(sessions)
    with fenced_operation_context(engine, session_id) as context:
        await seed_create_effect_receipts(sessions, context, {"partial": False, "settled": True})
    receipts = composer_tool_effect_receipts_table
    with engine.begin() as connection:
        assert connection.execute(update(receipts).where(receipts.c.tool_call_id == "partial").values(result_hash="0" * 64)).rowcount == 1
    with (
        fenced_operation_context(engine, session_id, operation_kind=SessionOperationKind.BLOB_READ) as context,
        pytest.raises(AuditIntegrityError, match="Composer effect receipt has inconsistent resource snapshot"),
    ):
        await svc.compute_snapshot(session_id=session_id, user_id="alice", session_operation_context=context)


def test_compute_snapshot_validates_already_read_state():
    state = _state(transforms=(("t", "passthrough"),))
    exec_svc = _ExecutionServiceDouble(_OK)
    exec_svc.validate.side_effect = AssertionError("must not re-read session state")
    svc = _make_service_with_execution_service(state, exec_svc)

    asyncio.run(
        svc.compute_snapshot(
            session_id=UUID("11111111-1111-1111-1111-111111111111"),
            user_id="alice",
            session_operation_context=_blob_read_context(),
        )
    )

    exec_svc.validate.assert_not_awaited()
    exec_svc.validate_state.assert_awaited_once_with(
        state,
        user_id="alice",
        session_id=UUID("11111111-1111-1111-1111-111111111111"),
        session_operation_context=_blob_read_context(),
        completion_gates=None,
        fresh=False,
    )


@pytest.mark.parametrize(("requested", "forwarded"), [({"fresh": True}, True), ({}, False)])
def test_compute_snapshot_forwards_fresh_to_validate_state(requested, forwarded):
    """The shareable-review mark asks for a fresh snapshot; the route's default stays on the memo."""
    state = _state(transforms=(("t", "passthrough"),))
    exec_svc = _ExecutionServiceDouble(_OK)
    svc = _make_service_with_execution_service(state, exec_svc)

    asyncio.run(
        svc.compute_snapshot(
            session_id=UUID("11111111-1111-1111-1111-111111111111"),
            user_id="alice",
            session_operation_context=_blob_read_context(),
            **requested,
        )
    )

    ((_args, kwargs),) = exec_svc.validate_state.calls
    assert kwargs["fresh"] is forwarded


def test_compute_snapshot_passes_persisted_completion_gates():
    """The record's completion_gates envelope reaches the readiness recompute."""
    from elspeth.web.composer.advisor_decision import AdvisorBlockCause, AdvisorSignoffGateFact
    from elspeth.web.execution.completion_gates import CompletionGateFacts

    state = _state(transforms=(("t", "passthrough"),))
    exec_svc = _ExecutionServiceDouble(_OK)
    svc = ReadinessService(
        execution_service=exec_svc,
        session_service=_make_session_service(
            composer_meta={
                "completion_gates": {
                    "schema_version": 2,
                    "advisor_signoff": {
                        "cause": "graph_rejected",
                        "suggestion": None,
                        "status": "blocked",
                        "detail": "The advisor sign-off could not be obtained; the pipeline cannot complete.",
                        "for_graph": "0" * 64,
                        "note": None,
                    },
                }
            }
        ),
        scoped_secret_resolver=_ScopedSecretResolverDouble(()),
        state_from_record=lambda _record: state,
    )

    asyncio.run(
        svc.compute_snapshot(
            session_id=UUID("11111111-1111-1111-1111-111111111111"),
            user_id="alice",
            session_operation_context=_blob_read_context(),
        )
    )

    ((args, kwargs),) = exec_svc.validate_state.calls
    assert args == (state,)
    assert kwargs["completion_gates"] == CompletionGateFacts(
        advisor_signoff=AdvisorSignoffGateFact(
            cause=AdvisorBlockCause.GRAPH_REJECTED,
            suggestion=None,
            detail="The advisor sign-off could not be obtained; the pipeline cannot complete.",
            for_graph="0" * 64,
            note=None,
        )
    )
    assert kwargs["session_operation_context"] is _blob_read_context()


def test_snapshot_preserves_raw_validation_result():
    result = ValidationResult(
        is_valid=False,
        checks=[],
        errors=[
            ValidationError(
                component_id="first",
                component_type="transform",
                message="first failed",
                suggestion="Fix first.",
                error_code=None,
            ),
            ValidationError(
                component_id="second",
                component_type="transform",
                message="second failed",
                suggestion="Fix second.",
                error_code=None,
            ),
        ],
        readiness=_blocked_readiness(),
        semantic_contracts=[],
    )
    svc = _make_service(_state(transforms=(("first", "passthrough"), ("second", "passthrough"))), result)

    snap = asyncio.run(
        svc.compute_snapshot(
            session_id=UUID("11111111-1111-1111-1111-111111111111"),
            user_id="alice",
            session_operation_context=_blob_read_context(),
        )
    )

    assert snap.validation_result == result


def test_validation_row_error_lists_component_ids():
    result = ValidationResult(
        is_valid=False,
        checks=[],
        errors=[
            ValidationError(
                component_id="out",
                component_type="sink",
                message="boom",
                suggestion=None,
                error_code=None,
            )
        ],
        readiness=_blocked_readiness(),
        semantic_contracts=[],
    )
    svc = _make_service(_state(), result)
    snap = asyncio.run(
        svc.compute_snapshot(
            session_id=UUID("11111111-1111-1111-1111-111111111111"),
            user_id="alice",
            session_operation_context=_blob_read_context(),
        )
    )
    row = _row(snap, "validation")
    assert row.status == "error"
    assert row.component_ids == ("out",)


def test_validation_row_drops_engineer_prefix_and_uses_problem_wording():
    """elspeth-901a404926: the Validation row must not leak the
    "[component_type] component_id:" engineer prefix ("[unknown] unknown: …")
    on a novice surface, and the summary reads "problem to fix"."""
    result = ValidationResult(
        is_valid=False,
        checks=[],
        errors=[
            ValidationError(
                component_id=None,
                component_type=None,
                message="Add an output step so your pipeline has somewhere to send its results.",
                suggestion=None,
                error_code="missing_sink",
            )
        ],
        readiness=_blocked_readiness(),
        semantic_contracts=[],
    )
    svc = _make_service(_state(), result)
    snap = asyncio.run(
        svc.compute_snapshot(
            session_id=UUID("11111111-1111-1111-1111-111111111111"),
            user_id="alice",
            session_operation_context=_blob_read_context(),
        )
    )
    row = _row(snap, "validation")
    assert row.summary == "1 problem to fix — see details"
    assert row.detail == "Add an output step so your pipeline has somewhere to send its results."
    assert "unknown" not in (row.detail or "")


def test_validation_row_pluralizes_and_joins_messages_only():
    result = ValidationResult(
        is_valid=False,
        checks=[],
        errors=[
            ValidationError(
                component_id=None,
                component_type=None,
                message="Add a data source so your pipeline has data to read.",
                suggestion=None,
                error_code="missing_source",
            ),
            ValidationError(
                component_id=None,
                component_type=None,
                message="Add an output step so your pipeline has somewhere to send its results.",
                suggestion=None,
                error_code="missing_sink",
            ),
        ],
        readiness=_blocked_readiness(),
        semantic_contracts=[],
    )
    svc = _make_service(_state(), result)
    snap = asyncio.run(
        svc.compute_snapshot(
            session_id=UUID("11111111-1111-1111-1111-111111111111"),
            user_id="alice",
            session_operation_context=_blob_read_context(),
        )
    )
    row = _row(snap, "validation")
    assert row.summary == "2 problems to fix — see details"
    assert row.detail == (
        "Add a data source so your pipeline has data to read.\nAdd an output step so your pipeline has somewhere to send its results."
    )


def test_plugin_trust_row_ok_summary_when_boundary_plugins_present():
    # Default source_plugin="csv" (a Source — kind-derived boundary), plus
    # the default ("out", "csv") sink (Sink — also kind-derived boundary).
    # Exercises the boundary branch of _build_plugin_trust_row.
    svc = _make_service(
        _state(transforms=(("t", "passthrough"),), sinks=(("out", "csv"),)),
        _OK,
    )
    snap = asyncio.run(
        svc.compute_snapshot(
            session_id=UUID("11111111-1111-1111-1111-111111111111"),
            user_id="alice",
            session_operation_context=_blob_read_context(),
        )
    )
    row = _row(snap, "plugin_trust")
    assert row.status == "ok"
    assert "external-boundary" in row.summary
    assert "source" in row.component_ids
    assert row.component_ids != ()


def test_llm_source_is_a_nondeterministic_external_boundary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from elspeth.plugins.sources.llm.source import LLMSource
    from elspeth.web.audit_readiness import service as service_module

    catalog = service_module._plugin_catalog_snapshot()
    isolated_catalog = {kind: dict(plugins) for kind, plugins in catalog.items()}
    isolated_catalog["source"]["llm"] = LLMSource
    monkeypatch.setattr(service_module, "_plugin_catalog_snapshot", lambda: isolated_catalog)
    state = CompositionState(
        sources={
            "briefing": SourceSpec(
                plugin="llm",
                on_success="out",
                options={},
                on_validation_failure="discard",
            )
        },
        nodes=(),
        edges=(),
        outputs=(make_output_spec("out", "csv"),),
        metadata=PipelineMetadata(name="t", description=""),
        version=1,
    )

    snap = asyncio.run(
        _make_service(state, _OK).compute_snapshot(
            session_id=UUID("11111111-1111-1111-1111-111111111111"),
            user_id="alice",
            session_operation_context=_blob_read_context(),
        )
    )

    row = _row(snap, "plugin_trust")
    assert LLMSource.determinism.value == "non_deterministic"
    assert row.status == "ok"
    assert "[source] source:briefing (llm)" in (row.detail or "")
    assert row.component_ids == ("source:briefing", "out")


def test_plugin_trust_row_ok_summary_when_no_boundary_plugins():
    # Source=None and sinks=() means no source-or-sink kind in the
    # composition. With only an internal transform (passthrough,
    # determinism=DETERMINISTIC), the (kind, determinism) predicate has
    # nothing to classify as boundary — exercises the no-boundary branch.
    svc = _make_service(
        _state(
            source_plugin=None,
            transforms=(("t", "passthrough"),),
            sinks=(),
        ),
        _OK,
    )
    snap = asyncio.run(
        svc.compute_snapshot(
            session_id=UUID("11111111-1111-1111-1111-111111111111"),
            user_id="alice",
            session_operation_context=_blob_read_context(),
        )
    )
    row = _row(snap, "plugin_trust")
    assert row.status == "ok"
    assert row.summary == "All plugins operate on pipeline data"
    assert row.component_ids == ()


def test_plugin_trust_row_error_on_unknown_plugin():
    # NodeSpec.plugin is str | None; a None plugin reaches the unknown
    # branch in _build_plugin_trust_row (service.py:153-162) and flips the
    # row to status="error".
    svc = _make_service(
        _state(transforms=(("bad", None),)),
        _OK,
    )
    snap = asyncio.run(
        svc.compute_snapshot(
            session_id=UUID("11111111-1111-1111-1111-111111111111"),
            user_id="alice",
            session_operation_context=_blob_read_context(),
        )
    )
    row = _row(snap, "plugin_trust")
    assert row.status == "error"
    assert row.summary == "Unknown plugin in composition"
    assert "bad" in row.component_ids


def test_provenance_warning_on_identity_advisory():
    result = ValidationResult(
        is_valid=True,
        checks=[
            ValidationCheck(
                name="identity_node_advisory",
                passed=True,
                detail=("Node 'pass' is an identity-shaped passthrough between 'source' and sink 'out'."),
                affected_nodes=("pass",),  # structured field; no prose parse needed
                outcome_code=None,
            )
        ],
        errors=[],
        readiness=_ready_readiness(),
        semantic_contracts=[],
    )
    svc = _make_service(_state(transforms=(("pass", "passthrough"),)), result)
    snap = asyncio.run(
        svc.compute_snapshot(
            session_id=UUID("11111111-1111-1111-1111-111111111111"),
            user_id="alice",
            session_operation_context=_blob_read_context(),
        )
    )
    row = _row(snap, "provenance")
    assert row.status == "warning"
    assert "pass" in (row.detail or "")
    assert "pass" in row.component_ids


def test_provenance_not_applicable_when_identity_advisory_check_was_skipped():
    result = ValidationResult(
        is_valid=False,
        checks=[
            ValidationCheck(
                name="identity_node_advisory",
                passed=False,
                detail="Skipped: path_allowlist failed",
                affected_nodes=(),
                outcome_code="validation.skipped_after_failure",
            )
        ],
        errors=[
            ValidationError(
                component_id="source",
                component_type="source",
                message="Path traversal blocked",
                suggestion="Use a file within the blobs directory.",
                error_code=None,
            )
        ],
        readiness=_blocked_readiness(),
        semantic_contracts=[],
    )
    svc = _make_service(_state(), result)
    snap = asyncio.run(
        svc.compute_snapshot(
            session_id=UUID("11111111-1111-1111-1111-111111111111"),
            user_id="alice",
            session_operation_context=_blob_read_context(),
        )
    )

    row = _row(snap, "provenance")
    assert row.status == "not_applicable"
    assert row.summary == "Provenance check did not run"
    assert row.detail == "Skipped: path_allowlist failed"


def test_provenance_not_applicable_when_validation_failed_before_identity_advisory():
    result = ValidationResult(
        is_valid=False,
        checks=[
            ValidationCheck(
                name="path_allowlist",
                passed=False,
                detail="Source path is outside allowed source directories",
                affected_nodes=(),
                outcome_code=None,
            )
        ],
        errors=[
            ValidationError(
                component_id="source",
                component_type="source",
                message="Path traversal blocked",
                suggestion="Use a file within the blobs directory.",
                error_code=None,
            )
        ],
        readiness=_blocked_readiness(),
        semantic_contracts=[],
    )
    svc = _make_service(_state(), result)
    snap = asyncio.run(
        svc.compute_snapshot(
            session_id=UUID("11111111-1111-1111-1111-111111111111"),
            user_id="alice",
            session_operation_context=_blob_read_context(),
        )
    )

    row = _row(snap, "provenance")
    assert row.status == "not_applicable"
    assert row.summary == "Provenance check did not run"
    assert row.detail == "Validation failed before provenance advisory analysis could run"


def _retention_row(svc: ReadinessService) -> ReadinessRow:
    snap = asyncio.run(
        svc.compute_snapshot(
            session_id=UUID("11111111-1111-1111-1111-111111111111"),
            user_id="alice",
            session_operation_context=_blob_read_context(),
        )
    )
    return _row(snap, "retention")


def test_retention_row_describes_unavailable_cleanup():
    row = _retention_row(_make_service(_state(), _OK))
    assert row == ReadinessRow(
        id="retention",
        label="Retention",
        status="not_applicable",
        summary=RETENTION_ROW_SUMMARY,
        detail=RETENTION_ROW_DETAIL,
        component_ids=(),
    )
    assert "Payload cleanup is unavailable" in row.summary
    assert row.detail is not None
    assert "purge" not in row.detail
    assert "retention_days" not in row.detail
    assert "replay" in row.detail
    assert "Keep payloads with their database" in row.detail
    assert not any(character.isdigit() for character in row.summary + row.detail)


def test_llm_interpretations_not_applicable_when_no_llm_transforms():
    """No LLM transforms in the composition → not_applicable.

    Also asserts the service short-circuits: it does NOT query the
    session-service for interpretation events when there's nothing to
    interpret. This keeps the per-snapshot read cost zero for the
    common non-LLM composition.
    """
    svc = _make_service(_state(transforms=(("t", "passthrough"),)), _OK)
    snap = asyncio.run(
        svc.compute_snapshot(
            session_id=UUID("11111111-1111-1111-1111-111111111111"),
            user_id="alice",
            session_operation_context=_blob_read_context(),
        )
    )
    row = _row(snap, "llm_interpretations")
    assert row.status == "not_applicable"
    assert row.summary == "No LLM transforms in this composition"
    assert row.component_ids == ()
    # No interpretation-events query was issued (short-circuit).
    sess_svc = svc._session_service  # type: ignore[attr-defined]
    sess_svc.list_interpretation_events.assert_not_called()


def test_llm_interpretations_are_source_specific_and_not_applicable_for_source_only() -> None:
    """A rowless LLM source has no row/model interpretation-event lifecycle."""
    svc = _make_service(_state(source_plugin="llm", transforms=()), _OK)
    snap = asyncio.run(
        svc.compute_snapshot(
            session_id=UUID("11111111-1111-1111-1111-111111111111"),
            user_id="alice",
            session_operation_context=_blob_read_context(),
        )
    )

    row = _row(snap, "llm_interpretations")
    assert row.status == "not_applicable"
    assert row.summary == "LLM source prompts do not use interpretation review"
    assert row.detail is not None
    assert "one authored prompt" in row.detail
    assert "row interpretation events" in row.detail
    assert "transform" not in row.summary.lower()
    assert "transform" not in row.detail.lower()
    assert row.component_ids == ()
    session_service = svc._session_service  # type: ignore[attr-defined]
    session_service.list_interpretation_events.assert_not_called()


def test_llm_interpretations_not_applicable_when_llm_present_but_no_events():
    """LLM transforms present, no interpretation events yet → not_applicable.

    The surfacing hasn't been triggered yet — the panel reports the
    distinction between "this composition will never interpret" (no
    LLM) and "this composition could interpret but hasn't yet".
    """
    svc = _make_service(_state(transforms=(("j", "llm"),)), _OK)
    snap = asyncio.run(
        svc.compute_snapshot(
            session_id=UUID("11111111-1111-1111-1111-111111111111"),
            user_id="alice",
            session_operation_context=_blob_read_context(),
        )
    )
    row = _row(snap, "llm_interpretations")
    assert row.status == "not_applicable"
    assert row.summary == "No interpretation events yet for this composition"
    assert row.component_ids == ()


def test_llm_source_does_not_override_transform_interpretation_semantics() -> None:
    svc = _make_service(_state(source_plugin="llm", transforms=(("j", "llm"),)), _OK)
    snap = asyncio.run(
        svc.compute_snapshot(
            session_id=UUID("11111111-1111-1111-1111-111111111111"),
            user_id="alice",
            session_operation_context=_blob_read_context(),
        )
    )

    row = _row(snap, "llm_interpretations")
    assert row.status == "not_applicable"
    assert row.summary == "No interpretation events yet for this composition"
    session_service = svc._session_service  # type: ignore[attr-defined]
    assert len(session_service.list_interpretation_events.calls) == 2


def test_llm_interpretations_warning_when_pending_events_present():
    """Any PENDING interpretation event → warning + node ids in component_ids."""
    events = {
        "opt_out": [],
        "scoped": [
            _make_event(
                choice=InterpretationChoice.PENDING,
                affected_node_id="j",
                user_term="cool",
            ),
        ],
    }
    svc = _make_service(_state(transforms=(("j", "llm"),)), _OK, interpretation_events=events)
    snap = asyncio.run(
        svc.compute_snapshot(
            session_id=UUID("11111111-1111-1111-1111-111111111111"),
            user_id="alice",
            session_operation_context=_blob_read_context(),
        )
    )
    row = _row(snap, "llm_interpretations")
    assert row.status == "warning"
    assert row.summary == "1 pending interpretation review"
    assert row.component_ids == ("j",)
    assert row.detail is not None
    assert "cool" in row.detail


def test_incomplete_history_keeps_pending_review_and_component() -> None:
    from elspeth.web.audit_readiness.service import _build_llm_interpretations_row

    row = _build_llm_interpretations_row(
        has_llm_transform=True,
        llm_nodes={"j": make_node_spec("j", "llm")},
        has_llm_source=False,
        opted_out=False,
        events=[_make_event(choice=InterpretationChoice.PENDING, affected_node_id="j", user_term="cool")],
        omitted=2,
    )
    assert row.status == "warning"
    assert "1 pending interpretation review" in row.summary
    assert "Unreadable records omitted: 2" in row.summary
    assert row.detail == "- cool (node j)"
    assert row.component_ids == ("j",)


def _interpretation_row(state: CompositionState, *events: InterpretationEventRecord) -> ReadinessRow:
    svc = _make_service(state, _OK, interpretation_events={"history": list(events)})
    snap = asyncio.run(svc.compute_snapshot(session_id=_TEST_SESSION_ID, user_id="alice", session_operation_context=_blob_read_context()))
    return _row(snap, "llm_interpretations")


@pytest.mark.parametrize("changed", [False, True], ids=["second-card-still-open", "approved-prompt-changed"])
def test_readiness_counts_open_reviews_carried_from_the_previous_state(changed: bool) -> None:
    from tests.unit.web.composer.test_prompt_patch_reviews import _approved_state
    from tests.unit.web.test_open_unfit_reviews import _with, _with_row

    previous = UUID(int=10)
    prompt = _make_event(
        choice=InterpretationChoice.ACCEPTED_AS_DRAFTED,
        affected_node_id="code_themes",
        composition_state_id=previous,
        kind=InterpretationKind.LLM_PROMPT_TEMPLATE,
        user_term="llm_prompt_template:code_themes",
    )
    model = _make_event(
        choice=InterpretationChoice.ACCEPTED_AS_DRAFTED if changed else InterpretationChoice.PENDING,
        affected_node_id="code_themes",
        composition_state_id=previous,
        event_id=UUID(int=11),
        kind=InterpretationKind.LLM_MODEL_CHOICE,
        user_term="llm_model_choice:code_themes",
    )
    state = _with_row(_approved_state(), "llm_prompt_template", event_id=str(prompt.id))
    if changed:
        state = _with_row(state, "llm_model_choice", event_id=str(model.id))
        assert _interpretation_row(state, prompt, model).summary == "2 interpretation(s) resolved"
        state = _with(state, system_prompt="Classify by urgency.")
        owed = "llm_prompt_template"
    else:
        state = _with_row(
            state, "llm_model_choice", status="pending", event_id=None, accepted_value=None, resolved_prompt_template_hash=None
        )
        owed = "llm_model_choice"
    row = _interpretation_row(state, prompt, model)
    assert (row.status, row.summary) == ("warning", "1 pending interpretation review")
    assert row.detail == f"- {owed}:code_themes (node code_themes)"
    assert row.component_ids == ("code_themes",)
    if not changed:
        current = replace(model, composition_state_id=_TEST_COMPOSITION_STATE_ID)
        assert _interpretation_row(state, prompt, current) == row
        assert _interpretation_row(state) == row


def test_readiness_ignores_an_open_card_from_an_abandoned_draft() -> None:
    state = _state(transforms=(("j", "llm"),))
    old = _make_event(choice=InterpretationChoice.PENDING, affected_node_id="j", composition_state_id=UUID(int=10))
    assert _interpretation_row(state, old).status == "not_applicable"
    assert _interpretation_row(state, replace(old, composition_state_id=_TEST_COMPOSITION_STATE_ID)).status == "warning"


@pytest.mark.parametrize("choice", [InterpretationChoice.SUPERSEDED, InterpretationChoice.ABANDONED])
def test_retired_card_is_not_a_resolution(choice: InterpretationChoice) -> None:
    pending = _make_event(choice=InterpretationChoice.PENDING, affected_node_id="j")
    retired = replace(pending, choice=choice, resolved_at=pending.created_at)
    assert _interpretation_row(_state(transforms=(("j", "llm"),)), retired).status == "not_applicable"


def test_profiled_step_names_the_current_profile_without_claiming_a_review_time_model() -> None:
    state = _state(transforms=(("j", "llm"),))
    state = state.with_node(replace(state.nodes[0], options={"profile": "standard"}))
    approval = _make_event(
        choice=InterpretationChoice.ACCEPTED_AS_DRAFTED,
        affected_node_id="j",
        runtime_model_identifier_at_resolve=None,
        runtime_model_version_at_resolve=None,
    )
    assert _interpretation_row(state, approval).detail == "j — Current profile standard. Runtime model not recorded at review."


def test_model_line_keeps_the_amendment_and_distinguishes_steps() -> None:
    state = _state(transforms=(("j", "llm"), ("k", "llm")))
    prompt = _make_event(choice=InterpretationChoice.ACCEPTED_AS_DRAFTED, affected_node_id="j", runtime_model_identifier_at_resolve="m")
    model = replace(
        prompt, id=UUID(int=4), kind=InterpretationKind.LLM_MODEL_CHOICE, choice=InterpretationChoice.AMENDED, accepted_value="new"
    )
    other = replace(prompt, id=UUID(int=5), affected_node_id="k")
    assert _interpretation_row(state, model, prompt, other).detail == (
        "j — Runtime model at review m (version 2026-01-01). Amended to new.\nk — Runtime model at review m (version 2026-01-01)"
    )


def test_llm_interpretations_ok_when_all_events_resolved():
    """All events resolved (USER_APPROVED + accepted) → ok."""
    events = {
        "opt_out": [],
        "scoped": [
            _make_event(
                choice=InterpretationChoice.ACCEPTED_AS_DRAFTED,
                affected_node_id="j",
                event_id=UUID("00000000-0000-0000-0000-00000000000a"),
            ),
            _make_event(
                choice=InterpretationChoice.AMENDED,
                affected_node_id="j",
                event_id=UUID("00000000-0000-0000-0000-00000000000b"),
            ),
        ],
    }
    svc = _make_service(_state(transforms=(("j", "llm"),)), _OK, interpretation_events=events)
    snap = asyncio.run(
        svc.compute_snapshot(
            session_id=UUID("11111111-1111-1111-1111-111111111111"),
            user_id="alice",
            session_operation_context=_blob_read_context(),
        )
    )
    row = _row(snap, "llm_interpretations")
    assert row.status == "ok"
    assert row.summary == "2 interpretation(s) resolved"
    assert row.detail == "j — Runtime model at review anthropic/claude-opus-4-7 (version 2026-01-01)"
    assert row.component_ids == ("j",)


def test_llm_interpretations_not_applicable_when_session_opted_out():
    """Session-wide opt-out → not_applicable with an explicit note.

    The opt-out signal is read via a SEPARATE query
    (sources=[AUTO_INTERPRETED_OPT_OUT]) because the opt-out row is
    written with composition_state_id=NULL and would not match a
    composition-state-scoped WHERE clause.
    """
    events = {
        "opt_out": [
            _make_event(
                choice=InterpretationChoice.OPTED_OUT,
                interpretation_source=InterpretationSource.AUTO_INTERPRETED_OPT_OUT,
            )
        ],
        "scoped": [],
    }
    svc = _make_service(_state(transforms=(("j", "llm"),)), _OK, interpretation_events=events)
    snap = asyncio.run(
        svc.compute_snapshot(
            session_id=UUID("11111111-1111-1111-1111-111111111111"),
            user_id="alice",
            session_operation_context=_blob_read_context(),
        )
    )
    row = _row(snap, "llm_interpretations")
    assert row.status == "not_applicable"
    assert "opted out" in row.summary.lower()
    assert row.detail is not None
    assert "stop asking" in row.detail
    assert "still require" in row.detail


@pytest.mark.parametrize("fresh", [False, True])
def test_opt_out_preserves_pending_warning_and_durable_snapshot_reads_are_strict(fresh: bool) -> None:
    events = {
        "opt_out": [
            _make_event(choice=InterpretationChoice.OPTED_OUT, interpretation_source=InterpretationSource.AUTO_INTERPRETED_OPT_OUT)
        ],
        "scoped": [_make_event(choice=InterpretationChoice.PENDING)],
    }
    svc = _make_service(_state(transforms=(("j", "llm"),)), _OK, interpretation_events=events)
    snap = asyncio.run(
        svc.compute_snapshot(
            session_id=UUID("11111111-1111-1111-1111-111111111111"),
            user_id="alice",
            session_operation_context=_blob_read_context(),
            fresh=fresh,
        )
    )
    assert _row(snap, "llm_interpretations").summary == "1 pending interpretation review"
    assert [kw["published_only"] for _, kw in svc._session_service.list_interpretation_events.calls] == [not fresh, not fresh]


def test_llm_interpretations_ok_when_auto_interpreted_no_surfaces_baked_in():
    """auto_interpreted_no_surfaces rows count as resolved, NOT as opt-out.

    Distinct from AUTO_INTERPRETED_OPT_OUT: AUTO_INTERPRETED_NO_SURFACES
    is the rate-cap-baked-in case where the LLM produced the
    interpretation silently because the surface budget was exhausted.
    The user did NOT opt out session-wide; this composition state
    simply has resolved interpretations bound to it. The row should
    surface as ok.
    """
    events = {
        "opt_out": [],
        "scoped": [
            _make_event(
                choice=InterpretationChoice.OPTED_OUT,
                interpretation_source=InterpretationSource.AUTO_INTERPRETED_NO_SURFACES,
                affected_node_id=None,  # NULL per the source-conditional CHECK
                user_term=None,
            ),
        ],
    }
    svc = _make_service(_state(transforms=(("j", "llm"),)), _OK, interpretation_events=events)
    snap = asyncio.run(
        svc.compute_snapshot(
            session_id=UUID("11111111-1111-1111-1111-111111111111"),
            user_id="alice",
            session_operation_context=_blob_read_context(),
        )
    )
    row = _row(snap, "llm_interpretations")
    assert row.status == "ok"
    assert row.summary == "1 interpretation resolved"
    # affected_node_id is NULL on this row shape, so component_ids
    # excludes it (the dedup-and-sort projection skips None).
    assert row.component_ids == ()


def test_llm_interpretations_ok_when_composer_and_runtime_models_differ():
    """Composer drafter and runtime executor models are different roles.

    ``model_identifier`` records which composer LLM drafted the
    interpretation surface. ``runtime_model_identifier_at_resolve`` records
    which pipeline LLM will execute the resolved prompt. A mismatch between
    those two fields is normal and must not be reported as a rotated model.
    """
    events = {
        "opt_out": [],
        "scoped": [
            _make_event(
                choice=InterpretationChoice.ACCEPTED_AS_DRAFTED,
                affected_node_id="j",
                runtime_model_identifier_at_resolve="anthropic/claude-sonnet-4-5",
            ),
        ],
    }
    svc = _make_service(_state(transforms=(("j", "llm"),)), _OK, interpretation_events=events)
    snap = asyncio.run(
        svc.compute_snapshot(
            session_id=UUID("11111111-1111-1111-1111-111111111111"),
            user_id="alice",
            session_operation_context=_blob_read_context(),
        )
    )
    row = _row(snap, "llm_interpretations")
    assert row.status == "ok"
    assert row.detail == "j — Runtime model at review anthropic/claude-sonnet-4-5 (version 2026-01-01)"
    assert row.component_ids == ("j",)


def test_llm_interpretations_ok_when_runtime_model_matches_recorded():
    """F-19 parity case: runtime_model_identifier_at_resolve equals
    model_identifier (the common case where the operator did not rotate models)
    → row stays ``ok``; no drift warning is emitted.

    Pins the boundary so a regression that always-emits a drift warning
    surfaces immediately.
    """
    events = {
        "opt_out": [],
        "scoped": [
            _make_event(
                choice=InterpretationChoice.ACCEPTED_AS_DRAFTED,
                affected_node_id="j",
                # Both equal — factory default for both fields when resolved.
            ),
        ],
    }
    svc = _make_service(_state(transforms=(("j", "llm"),)), _OK, interpretation_events=events)
    snap = asyncio.run(
        svc.compute_snapshot(
            session_id=UUID("11111111-1111-1111-1111-111111111111"),
            user_id="alice",
            session_operation_context=_blob_read_context(),
        )
    )
    row = _row(snap, "llm_interpretations")
    assert row.status == "ok"


def test_llm_interpretations_opt_out_overrides_runtime_model_drift():
    """Status precedence pin: session-wide opt-out is a stronger statement
    than runtime-model drift; opt-out keeps the row at ``not_applicable``
    even if scoped events would otherwise emit a drift warning.

    Without this pin a future drift implementation that blindly downgrades
    ``not_applicable`` to ``warning`` would silently leak opt-out as a
    warning state.
    """
    events = {
        "opt_out": [
            _make_event(
                choice=InterpretationChoice.OPTED_OUT,
                interpretation_source=InterpretationSource.AUTO_INTERPRETED_OPT_OUT,
            )
        ],
        "scoped": [],
    }
    svc = _make_service(_state(transforms=(("j", "llm"),)), _OK, interpretation_events=events)
    snap = asyncio.run(
        svc.compute_snapshot(
            session_id=UUID("11111111-1111-1111-1111-111111111111"),
            user_id="alice",
            session_operation_context=_blob_read_context(),
        )
    )
    row = _row(snap, "llm_interpretations")
    assert row.status == "not_applicable"


def test_secrets_not_applicable_when_no_refs():
    svc = _make_service(_state(), _OK, inventory=())
    snap = asyncio.run(
        svc.compute_snapshot(
            session_id=UUID("11111111-1111-1111-1111-111111111111"),
            user_id="alice",
            session_operation_context=_blob_read_context(),
        )
    )
    assert _row(snap, "secrets").status == "not_applicable"


def test_secrets_not_applicable_when_secret_refs_check_reports_no_refs():
    result = ValidationResult(
        is_valid=True,
        checks=[
            ValidationCheck(
                name="secret_refs",
                passed=True,
                detail="Secret scan completed without references",
                affected_nodes=(),
                outcome_code="secret_refs.no_refs",
            )
        ],
        errors=[],
        readiness=_ready_readiness(),
        semantic_contracts=[],
    )
    svc = _make_service(_state(), result, inventory=())
    snap = asyncio.run(
        svc.compute_snapshot(
            session_id=UUID("11111111-1111-1111-1111-111111111111"),
            user_id="alice",
            session_operation_context=_blob_read_context(),
        )
    )

    row = _row(snap, "secrets")
    assert row.status == "not_applicable"
    assert row.summary == "No secret references in this composition"


def test_secrets_not_applicable_when_no_ref_check_has_unrelated_inventory():
    result = ValidationResult(
        is_valid=True,
        checks=[
            ValidationCheck(
                name="secret_refs",
                passed=True,
                detail="Secret scan completed without references",
                affected_nodes=(),
                outcome_code="secret_refs.no_refs",
            )
        ],
        errors=[],
        readiness=_ready_readiness(),
        semantic_contracts=[],
    )
    svc = _make_service(
        _state(),
        result,
        inventory=(SecretInventoryItem(name="UNRELATED_API_KEY", scope="user", available=True),),
    )
    snap = asyncio.run(
        svc.compute_snapshot(
            session_id=UUID("11111111-1111-1111-1111-111111111111"),
            user_id="alice",
            session_operation_context=_blob_read_context(),
        )
    )

    row = _row(snap, "secrets")
    assert row.status == "not_applicable"
    assert row.summary == "No secret references in this composition"


def test_resolved_secret_row_is_invariant_to_unrelated_owner_inventory():
    """Shared readiness is composition-scoped, never an owner inventory report."""
    result = ValidationResult(
        is_valid=True,
        checks=[
            ValidationCheck(
                name="secret_refs",
                passed=True,
                detail="All referenced secrets resolved",
                affected_nodes=("llm",),
                outcome_code="secret_refs.resolved",
            )
        ],
        errors=[],
        readiness=_ready_readiness(),
        semantic_contracts=[],
    )
    inventories = (
        (SecretInventoryItem(name="PIPELINE_KEY", scope="user", available=True),),
        (
            SecretInventoryItem(name="PIPELINE_KEY", scope="user", available=True),
            SecretInventoryItem(name="UNRELATED_ONE", scope="user", available=True),
            SecretInventoryItem(name="UNRELATED_TWO", scope="server", available=True),
        ),
    )

    rows = []
    for inventory in inventories:
        snapshot = asyncio.run(
            _make_service(_state(), result, inventory=inventory).compute_snapshot(
                session_id=UUID("11111111-1111-1111-1111-111111111111"),
                user_id="alice",
                session_operation_context=_blob_read_context(),
            )
        )
        rows.append(_row(snapshot, "secrets"))

    assert rows[0] == rows[1]
    assert rows[0].status == "ok"
    assert rows[0].summary == "All secret references resolve"
    assert rows[0].detail is None


def test_absent_secret_check_is_inventory_invariant_and_does_not_read_inventory():
    """An absent composition check cannot be inferred from owner-global refs."""
    inventories = (
        (),
        (
            SecretInventoryItem(name="UNRELATED_ONE", scope="user", available=True),
            SecretInventoryItem(name="UNRELATED_TWO", scope="server", available=True),
        ),
    )
    services = [_make_service(_state(), _OK, inventory=inventory) for inventory in inventories]
    rows = []
    for service in services:
        snapshot = asyncio.run(
            service.compute_snapshot(
                session_id=UUID("11111111-1111-1111-1111-111111111111"),
                user_id="alice",
                session_operation_context=_blob_read_context(),
            )
        )
        rows.append(_row(snapshot, "secrets"))

    content = [row.model_dump_json() for row in rows]
    digests = [hashlib.sha256(item.encode()).hexdigest() for item in content]
    assert content[0] == content[1]
    assert digests[0] == digests[1]
    assert rows[0].summary == "Secret reference check did not run"
    for service in services:
        resolver = service._scoped_secret_resolver
        assert isinstance(resolver, _ScopedSecretResolverDouble)
        assert resolver.list_refs.calls == []


def test_secrets_error_on_missing_refs():
    result = ValidationResult(
        is_valid=False,
        checks=[
            ValidationCheck(
                name="secret_refs",
                passed=False,
                detail="Missing secret references: openai_key",
                affected_nodes=(),  # no node attribution for secret check
                outcome_code="secret_refs.unresolved",
            )
        ],
        errors=[
            ValidationError(
                component_id=None,
                component_type=None,
                message="Cannot resolve secret references: openai_key",
                suggestion="Add via Secrets panel.",
                error_code="missing_secret_ref",  # structured discriminant
            )
        ],
        readiness=_blocked_readiness(),
        semantic_contracts=[],
    )
    svc = _make_service(_state(), result)
    snap = asyncio.run(
        svc.compute_snapshot(
            session_id=UUID("11111111-1111-1111-1111-111111111111"),
            user_id="alice",
            session_operation_context=_blob_read_context(),
        )
    )
    assert _row(snap, "secrets").status == "error"


def test_secrets_error_when_secret_refs_check_failed_without_typed_error():
    result = ValidationResult(
        is_valid=False,
        checks=[
            ValidationCheck(
                name="secret_refs",
                passed=False,
                detail="Secret reference validation failed",
                affected_nodes=(),
                outcome_code="secret_refs.unresolved",
            )
        ],
        errors=[],
        readiness=_blocked_readiness(),
        semantic_contracts=[],
    )
    svc = _make_service(_state(), result)
    snap = asyncio.run(
        svc.compute_snapshot(
            session_id=UUID("11111111-1111-1111-1111-111111111111"),
            user_id="alice",
            session_operation_context=_blob_read_context(),
        )
    )

    row = _row(snap, "secrets")
    assert row.status == "error"
    assert row.summary == "Secret reference check failed"


# The three values in service.py:262 _SECRET_ERROR_CODES are
# "missing_secret_ref", "fabricated_secret", and "disallowed_secret_ref" — the
# producer error codes from web/execution/validation.py:727/748/770. Only
# "missing_secret_ref" had explicit coverage; without per-code tests, a
# producer-side rename would silently demote the secrets row to ok/n_a and the
# audit panel would no longer surface the failure. One test per code keeps
# every membership entry load-bearing.


def test_secrets_error_on_fabricated_secret():
    result = ValidationResult(
        is_valid=False,
        checks=[],
        errors=[
            ValidationError(
                component_id=None,
                component_type=None,
                message="Fabricated secret reference: openai_key",
                suggestion="Define this secret before referencing it.",
                error_code="fabricated_secret",
            )
        ],
        readiness=_blocked_readiness(),
        semantic_contracts=[],
    )
    svc = _make_service(_state(), result)
    snap = asyncio.run(
        svc.compute_snapshot(
            session_id=UUID("11111111-1111-1111-1111-111111111111"),
            user_id="alice",
            session_operation_context=_blob_read_context(),
        )
    )
    assert _row(snap, "secrets").status == "error"


def test_secrets_error_on_disallowed_secret_ref():
    result = ValidationResult(
        is_valid=False,
        checks=[],
        errors=[
            ValidationError(
                component_id=None,
                component_type=None,
                message="Disallowed secret reference: ELSPETH_FINGERPRINT_KEY",
                suggestion="Choose a non-reserved secret name.",
                error_code="disallowed_secret_ref",
            )
        ],
        readiness=_blocked_readiness(),
        semantic_contracts=[],
    )
    svc = _make_service(_state(), result)
    snap = asyncio.run(
        svc.compute_snapshot(
            session_id=UUID("11111111-1111-1111-1111-111111111111"),
            user_id="alice",
            session_operation_context=_blob_read_context(),
        )
    )
    assert _row(snap, "secrets").status == "error"


def test_secrets_not_applicable_when_secret_check_was_skipped():
    result = ValidationResult(
        is_valid=False,
        checks=[
            ValidationCheck(
                name="path_allowlist",
                passed=False,
                detail="Source path is outside allowed source directories",
                affected_nodes=(),
                outcome_code=None,
            ),
            ValidationCheck(
                name="secret_refs",
                passed=False,
                detail="Skipped: path_allowlist failed",
                affected_nodes=(),
                outcome_code="validation.skipped_after_failure",
            ),
        ],
        errors=[
            ValidationError(
                component_id="source",
                component_type="source",
                message="Path traversal blocked",
                suggestion="Use a file within the blobs directory.",
                error_code=None,
            )
        ],
        readiness=_blocked_readiness(),
        semantic_contracts=[],
    )
    svc = _make_service(_state(), result)
    snap = asyncio.run(
        svc.compute_snapshot(
            session_id=UUID("11111111-1111-1111-1111-111111111111"),
            user_id="alice",
            session_operation_context=_blob_read_context(),
        )
    )

    row = _row(snap, "secrets")
    assert row.status == "not_applicable"
    assert row.summary == "Secret reference check did not run"
    assert row.detail == "Skipped: path_allowlist failed"


def test_plugin_trust_row_errors_on_non_catalog_plugin_name():
    svc = _make_service(
        _state(transforms=(("bad", "lmm"),)),
        _OK,
    )
    snap = asyncio.run(
        svc.compute_snapshot(
            session_id=UUID("11111111-1111-1111-1111-111111111111"),
            user_id="alice",
            session_operation_context=_blob_read_context(),
        )
    )

    row = _row(snap, "plugin_trust")
    assert row.status == "error"
    assert row.summary == "Unknown plugin in composition"
    assert row.component_ids == ("bad",)


def test_snapshot_raises_when_no_state():
    exec_svc = _ExecutionServiceDouble(_OK)
    sess_svc = _SessionServiceDouble(record=None)
    scoped_resolver = _ScopedSecretResolverDouble([])
    svc = ReadinessService(
        execution_service=exec_svc,
        session_service=sess_svc,
        scoped_secret_resolver=scoped_resolver,
    )
    with pytest.raises(LookupError, match="No composition state"):
        asyncio.run(
            svc.compute_snapshot(
                session_id=UUID("11111111-1111-1111-1111-111111111111"),
                user_id="alice",
                session_operation_context=_blob_read_context(),
            )
        )


# ── Module-private catalog helpers ────────────────────────────────────────────
#
# _plugin_catalog_snapshot / _is_registered_plugin / _get_plugin_class_for_kind
# are private but load-bearing: _record() (the entrypoint that classifies a
# composition's plugins as boundary-crossing) guards with _is_registered_plugin
# then resolves with _get_plugin_class_for_kind. The two helpers MUST share a
# single snapshot — otherwise a class registered between guard and resolve
# would slip past _record's safety net.


from typing import cast  # noqa: E402  — co-located with the helper-tests block.

from elspeth.web.audit_readiness import service as _service_mod  # noqa: E402


class TestPluginCatalogHelpers:
    """Covers the offensive-programming guards and the shared-snapshot
    invariant on the three private catalog helpers.
    """

    def test_is_registered_plugin_raises_on_unknown_kind(self) -> None:
        """The PluginKind Literal forbids "bogus" at type-check time, but the
        runtime guard exists for non-typed callers (test/REPL/JSON-dispatch).
        """
        with pytest.raises(ValueError, match="unknown plugin kind"):
            _service_mod._is_registered_plugin(cast(Any, "bogus"), "anything")

    def test_get_plugin_class_for_kind_raises_on_unknown_kind(self) -> None:
        """Mirrors _is_registered_plugin's offensive guard so both helpers
        fail loudly on the same bad input rather than diverging.
        """
        with pytest.raises(ValueError, match="unknown plugin kind"):
            _service_mod._get_plugin_class_for_kind(cast(Any, "bogus"), "anything")

    def test_get_plugin_class_for_kind_raises_descriptive_runtime_error_when_guard_skipped(
        self,
    ) -> None:
        """The previous implementation used ``next(...)`` which raised an
        opaque ``StopIteration``. The contract is: when ``_is_registered_plugin``
        returns False (or the caller skipped that guard), resolution must
        raise ``RuntimeError`` with enough context to identify the bug.
        """
        ghost = "definitely_not_a_real_plugin_zzzzz"
        assert _service_mod._is_registered_plugin("source", ghost) is False

        with pytest.raises(RuntimeError) as exc_info:
            _service_mod._get_plugin_class_for_kind("source", ghost)

        msg = str(exc_info.value)
        assert ghost in msg, "RuntimeError must name the missing plugin"
        assert "source" in msg, "RuntimeError must name the plugin kind"
        assert "_is_registered_plugin" in msg, (
            "RuntimeError must point to the guard the caller skipped — the "
            "diagnostic is useless if it doesn't tell the reader what was missed."
        )

    def test_is_registered_and_get_class_share_single_snapshot(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Structurally enforce the 'shared snapshot' contract: both helpers
        delegate to ``_plugin_catalog_snapshot()`` so monkeypatching that
        single function reroutes BOTH lookups together.
        """

        class _StubSource:
            name = "stub_src_for_shared_snapshot_test"

        fake_snapshot: dict[str, dict[str, type]] = {
            "source": {"stub_src_for_shared_snapshot_test": _StubSource},
            "transform": {},
            "sink": {},
        }
        monkeypatch.setattr(_service_mod, "_plugin_catalog_snapshot", lambda: fake_snapshot)

        # Membership query and class resolution both reroute through the
        # patched snapshot — they cannot disagree.
        assert _service_mod._is_registered_plugin("source", "stub_src_for_shared_snapshot_test") is True
        assert _service_mod._get_plugin_class_for_kind("source", "stub_src_for_shared_snapshot_test") is _StubSource

        # A name absent from the fake snapshot is rejected by BOTH paths.
        assert _service_mod._is_registered_plugin("source", "absent_from_fake") is False
        with pytest.raises(RuntimeError, match="not in catalog snapshot"):
            _service_mod._get_plugin_class_for_kind("source", "absent_from_fake")

    def test_plugin_manager_built_exactly_once_for_both_helpers(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The previous implementation instantiated ``PluginManager`` twice —
        once per helper — and relied on import-time stability to keep the
        two snapshots in sync. After the refactor, both helpers must share
        a single ``_plugin_catalog_snapshot()`` so ``PluginManager`` is built
        once per cache lifetime.
        """
        _service_mod._plugin_catalog_snapshot.cache_clear()

        import elspeth.plugins.infrastructure.manager as _manager_mod

        original = _manager_mod.PluginManager
        call_count = 0

        def _counting_manager(*args: object, **kwargs: object) -> object:
            nonlocal call_count
            call_count += 1
            return original(*args, **kwargs)

        monkeypatch.setattr(_manager_mod, "PluginManager", _counting_manager)

        # Two distinct entrypoints into the catalog. With separate
        # PluginManager instances per helper this would tick the counter
        # twice; with a shared snapshot the counter ticks once.
        _service_mod._is_registered_plugin("source", "no_such_plugin_zzz")
        with pytest.raises(RuntimeError):
            _service_mod._get_plugin_class_for_kind("source", "no_such_plugin_zzz")

        assert call_count == 1, (
            f"PluginManager instantiated {call_count} times; the shared-snapshot contract requires exactly 1 per cache lifetime."
        )


# ---------------------------------------------------------------------------
# Node-kind widening of the boundary inventory (elspeth-1c8a4b6199).
#
# The panel used to enumerate ``node_type == "transform"`` alone, so a
# boundary plugin hosted on a collector or an aggregation was silently
# dropped from the inventory — from the summary count, from ``detail``, and
# from ``component_ids``. These tests pin the widening at the level the
# defect lived: the row builder, called directly.
#
# ``web_scrape`` is a real registered transform declaring
# ``Determinism.EXTERNAL_CALL``, so no registry patching is needed and the
# ``@lru_cache``d ``_plugin_catalog_snapshot`` is never disturbed.
#
# "Latent, not live" is TRUE OF COLLECTORS ONLY — the two halves of this
# fix have different reachability, and conflating them understates it:
#
#   - COLLECTOR: latent. ``web_scrape`` on a collector is Stage-1 INVALID
#     (``collector_plugin_not_batch_aware``), and no shipped batch-aware
#     plugin declares a boundary determinism, so no runnable composition
#     reaches this classifier through a collector today.
#   - AGGREGATION: **LIVE.** That constraint is collector-only (it lives in
#     ``state.py``'s ``_collector_intrinsic_errors``); ``validate()``'s
#     aggregation arm never checks ``is_batch_aware``. Measured: both
#     ``web_scrape`` and ``llm`` on an aggregation node validate with ZERO
#     errors. So an EXTERNAL_CALL plugin on an aggregation was a real,
#     authorable composition whose boundary crossing this panel silently
#     omitted — not a defect waiting on a future plugin.
#
# The row builder never validates and reads only ``.determinism``,
# so it classifies the node regardless; these tests pin the classifier's
# contract, not a composition an operator can run today.
# ---------------------------------------------------------------------------


def _boundary_state(node_type: str) -> CompositionState:
    """csv source -> one ``web_scrape`` node of ``node_type`` -> csv sink."""
    return CompositionState(
        source=SourceSpec(
            plugin="csv",
            on_success="src_out",
            options={},
            on_validation_failure="quarantine",
        ),
        nodes=(make_node_spec("n1", "web_scrape", input="src_out", on_success="n1_out", node_type=node_type),),
        edges=(),
        outputs=(make_output_spec("out", "csv"),),
        metadata=PipelineMetadata(name="t", description=""),
        version=1,
    )


class TestPluginTrustNodeKindWidening:
    @pytest.mark.parametrize("node_type", ["collector", "aggregation"])
    def test_boundary_plugin_on_batch_node_kind_is_inventoried(self, node_type: str) -> None:
        """The defect, directly: the node must reach both ``detail`` and
        ``component_ids``. Before the widening it reached neither, and the
        summary undercounted by exactly one.
        """
        row = _service_mod._build_plugin_trust_row(_boundary_state(node_type))

        assert row.summary == "3 external-boundary plugin(s) recorded"
        assert "n1" in row.component_ids
        assert f"[{node_type}] n1 (web_scrape)" in (row.detail or "")

    @pytest.mark.parametrize("node_type", ["collector", "aggregation"])
    def test_batch_node_kind_matches_the_transform_control(self, node_type: str) -> None:
        """Same plugin, same wiring, only ``node_type`` differs. The
        inventory must be identical except for the node-kind label — the
        control is what proves the counts differ by exactly the widened
        node and not by some other effect of the edit.
        """
        widened = _service_mod._build_plugin_trust_row(_boundary_state(node_type))
        control = _service_mod._build_plugin_trust_row(_boundary_state("transform"))

        assert widened.status == control.status
        assert widened.summary == control.summary
        assert widened.component_ids == control.component_ids
        assert (widened.detail or "").replace(f"[{node_type}]", "[transform]") == (control.detail or "")

    def test_detail_reports_the_node_kind_not_the_registry_kind(self) -> None:
        """Collector-hosted plugins resolve through the TRANSFORM registry,
        so the naive detail line reads ``[transform] n1`` for a collector.
        The operator locates the component by the vocabulary they authored
        it in, so the label is the node kind.
        """
        detail = _service_mod._build_plugin_trust_row(_boundary_state("collector")).detail or ""

        assert "[collector] n1" in detail
        assert "[transform] n1" not in detail

    def test_plugin_less_structural_node_is_not_enumerated(self) -> None:
        """A gate carries ``plugin=None`` by contract. Enumerating it would
        route it to the ``unknown`` branch and flip the whole row to
        ``error`` — the regression the exclusion set exists to prevent.
        """
        state = CompositionState(
            source=SourceSpec(plugin="csv", on_success="src_out", options={}, on_validation_failure="quarantine"),
            nodes=(make_node_spec("g1", None, input="src_out", on_success="g1_out", node_type="gate"),),
            edges=(),
            outputs=(make_output_spec("out", "csv"),),
            metadata=PipelineMetadata(name="t", description=""),
            version=1,
        )

        row = _service_mod._build_plugin_trust_row(state)

        assert row.status == "ok"
        assert row.component_ids == ("source", "out")

    def test_node_type_vocabulary_is_an_exhaustive_partition(self) -> None:
        """The property that makes step 5 of ``boundary_expectations.py``'s
        checklist true: a NEW node type is enumerated by default, and
        opting one OUT of the audit inventory requires an explicit entry in
        ``_PLUGINLESS_NODE_TYPES``. Fails the day someone adds a node type
        without deciding which side it falls on.
        """
        declared = frozenset(get_args(NodeType))
        hosting = _service_mod.PLUGIN_HOSTING_NODE_TYPES
        pluginless = _service_mod._PLUGINLESS_NODE_TYPES

        assert hosting | pluginless == declared
        assert hosting & pluginless == frozenset()
        assert hosting == frozenset({"transform", "aggregation", "collector"})

    def test_llm_predicate_shares_the_node_kind_vocabulary(self) -> None:
        """``_composition_has_llm_transform`` is the third enumeration site,
        and its widening is a LIVE behaviour change — not the no-op an
        earlier revision of this docstring claimed.

        ``llm`` on an AGGREGATION node validates with zero composer errors:
        the batch-aware constraint is collector-only
        (``collector_plugin_not_batch_aware``, inside
        ``_collector_intrinsic_errors``), and the aggregation arm never
        checks ``is_batch_aware``. Before the widening that composition made
        the predicate return False, which rendered the
        ``llm_interpretations`` row ``not_applicable`` — "No LLM transforms
        in this pipeline" — a second false all-clear of this ticket's own
        shape on a different row.

        Reverting the widening fails THIS test (measured: exactly one
        failure), so the site is mutation-checked, not merely asserted.
        """
        assert _service_mod._composition_has_llm_transform(_boundary_state("transform")) is False

        for node_type in sorted(_service_mod.PLUGIN_HOSTING_NODE_TYPES):
            state = CompositionState(
                source=SourceSpec(plugin="csv", on_success="src_out", options={}, on_validation_failure="quarantine"),
                nodes=(make_node_spec("n1", "llm", input="src_out", on_success="n1_out", node_type=node_type),),
                edges=(),
                outputs=(make_output_spec("out", "csv"),),
                metadata=PipelineMetadata(name="t", description=""),
                version=1,
            )
            assert _service_mod._composition_has_llm_transform(state) is True, node_type
