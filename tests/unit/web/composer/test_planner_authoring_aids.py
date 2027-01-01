"""Live-rendered planner authoring aids checked against the real catalog.

The aids exist because the 2026-07-22 pack stress test showed cold planners
fabricating ``blob_id`` values and missing the source options contract: the
pack had rules but no worked exemplars, and the ``no_deployment_plugin_facts``
gate (correctly) forbids plugin literals in the static prompts. These tests
enforce the self-verifying-teaching contract: the exact flat canonical
documents nested in the prompt's provider envelopes are run through
``build_set_pipeline_candidate`` against the real catalog, so a drifting
exemplar fails CI. Direct controls require user-supplied deployment values
before validation can succeed.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from threading import Barrier
from types import SimpleNamespace
from typing import Any, get_args
from uuid import uuid4

import pytest
from jsonschema import Draft202012Validator
from sqlalchemy import insert
from sqlalchemy.pool import StaticPool

from elspeth.contracts.composer_llm_audit import ToolContractDialect
from elspeth.plugins.transforms.azure.prompt_shield import SAMPLE_CONNECTION_VALUES as SHIELD_SAMPLE_CONNECTION_VALUES
from elspeth.web.catalog.policy_view import PolicyCatalogView
from elspeth.web.catalog.schemas import PluginSummary
from elspeth.web.composer import planner_authoring_aids
from elspeth.web.composer.error_codes import REQUIRED_CONTROL_MODE_FACT
from elspeth.web.composer.planner_authoring_aids import (
    PLACEHOLDER_BLOB_ID,
    build_planner_authoring_aids,
    discovery_digest,
    discovery_digest_detail_tools,
    fork_coalesce_exemplar_args,
    planner_expression_grammar,
    planner_model_catalog,
    source_custody_exemplar_args,
)
from elspeth.web.composer.state import CompositionState, PipelineMetadata
from elspeth.web.composer.tools import ToolContext, build_set_pipeline_candidate
from elspeth.web.coordination.sqlite_authority import SQLiteLocalSessionOperationAuthority
from elspeth.web.dependencies import create_catalog_service
from elspeth.web.plugin_policy.models import PluginAvailabilitySnapshot
from elspeth.web.sessions.engine import create_session_engine
from elspeth.web.sessions.models import chat_messages_table, sessions_table
from elspeth.web.sessions.schema import initialize_session_schema
from tests.fixtures.deployment_options import AZURE_SAFETY_OPTIONS
from tests.fixtures.identities import ensure_test_identity
from tests.helpers.composer_effect_origins import effect_binder
from tests.helpers.session_fences import fenced_operation_context
from tests.helpers.tool_calls import execute_tool as _dispatch_tool


def _empty_state() -> CompositionState:
    return CompositionState(source=None, nodes=(), edges=(), outputs=(), metadata=PipelineMetadata(), version=1)


def test_reviewed_slots_teaching_requires_all_queries_to_render_node_template() -> None:
    view, _snapshot = _trained_view()
    rendered = "\n".join(build_planner_authoring_aids(view)["llm_output_contract"]["rules"])
    assert "Reviewed slots belong in the node-level template." not in rendered
    assert "all queries use the node-level template" in rendered
    assert "rejected at staging" in rendered
    assert "NEVER put {{interpretation:...}} tokens inside a queries.*.template" in rendered
    assert "{{ row.<variable> }}" in rendered
    assert "{{ lookup.<key> }}" in rendered


def test_dependent_questions_keep_the_required_check_between_model_steps() -> None:
    view, _snapshot = _trained_view()
    rendered = "\n".join(build_planner_authoring_aids(view)["fork_coalesce"]["rules"])

    assert (
        "When a required check must stand between dependent questions, use separate model steps with that check between them." in rendered
    )


def test_required_control_text_distinguishes_input_and_output_adjacency(tmp_path: Path) -> None:
    from elspeth.contracts.plugin_capabilities import PluginCapability

    root = Path(__file__).resolve().parents[4]
    skill = " ".join((root / "src/elspeth/web/composer/skills/pipeline_composer.md").read_text(encoding="utf-8").split())
    reference = " ".join((root / "docs/reference/configuration.md").read_text(encoding="utf-8").split())
    view, _snapshot = _direct_control_view(tmp_path, control_mode="required")
    live = planner_authoring_aids.required_control_authoring_instruction(view, PluginCapability.PROMPT_SHIELD)
    input_rule = "coalesces with `merge: union`, `passthrough`, `keyword_filter` and pass-through checks may intervene"
    output_rule = "after it, only gates, queues, row unions and pass-through checks may intervene"

    assert input_rule in skill and output_rule in skill
    assert input_rule in reference
    assert "coalesces with merge: union, passthrough, keyword_filter and pass-through check steps" in live
    assert "After a model, only gates, queues, row unions and pass-through checks may intervene" in reference


def _trained_view() -> tuple[PolicyCatalogView, PluginAvailabilitySnapshot]:
    catalog = create_catalog_service()
    snapshot = PluginAvailabilitySnapshot.for_trained_operator(catalog)
    return PolicyCatalogView.for_trained_operator(catalog, snapshot), snapshot


@pytest.mark.parametrize("missing_selection", [False, True])
def test_profile_selection_distinguishes_explicit_none_from_corrupt_snapshot(tmp_path: Path, missing_selection: bool) -> None:
    from dataclasses import replace

    from elspeth.web.plugin_policy.models import PluginId

    view, snapshot = _profile_view(tmp_path)
    llm_id = PluginId("transform", "llm")
    selections = tuple(
        (plugin_id, None if plugin_id == llm_id else alias)
        for plugin_id, alias in snapshot.selected_profile_aliases
        if not (missing_selection and plugin_id == llm_id)
    )
    altered = replace(snapshot, selected_profile_aliases=selections)
    altered_view = PolicyCatalogView(view._full, altered, view._profiles)
    if missing_selection:
        with pytest.raises(KeyError) as caught:
            planner_authoring_aids._usable_llm_profile_alias(altered_view)
        assert caught.value.args == (llm_id,)
    else:
        assert planner_authoring_aids._usable_llm_profile_alias(altered_view) == dict(snapshot.usable_profile_aliases)[llm_id][0]


def _compiler_manager_with_llm_source() -> Any:
    """Required-policy registry while production source discovery stays off."""
    from elspeth.plugins.infrastructure.discovery import create_dynamic_hookimpl
    from elspeth.plugins.infrastructure.manager import PluginManager
    from elspeth.plugins.sources.llm import LLMSource

    class _CompilerLLMSource(LLMSource):
        determinism = LLMSource.determinism
        source_file_hash = "sha256:0123456789abcdef"

    manager = PluginManager()
    manager.register_builtin_plugins()
    if all(source.name != "llm" for source in manager.get_sources()):
        manager.register(create_dynamic_hookimpl([_CompilerLLMSource], "elspeth_get_source"))
    return manager


def _catalog_with_llm_source() -> Any:
    from elspeth.web.catalog.service import CatalogServiceImpl

    return CatalogServiceImpl(_compiler_manager_with_llm_source())


def test_authoring_aids_memo_access_is_locked(monkeypatch: pytest.MonkeyPatch) -> None:
    """Lookup, eviction, and insertion are locked while cold builds remain off-lock."""

    class LockCheckedMemo(dict[str, dict[str, Any]]):
        def _assert_locked(self) -> None:
            assert planner_authoring_aids._AIDS_MEMO_LOCK.locked()

        def get(self, key: str, default: Any = None) -> Any:
            self._assert_locked()
            return super().get(key, default)

        def __len__(self) -> int:
            self._assert_locked()
            return super().__len__()

        def __setitem__(self, key: str, value: dict[str, Any]) -> None:
            self._assert_locked()
            super().__setitem__(key, value)

        def __iter__(self) -> Iterator[str]:
            self._assert_locked()
            return super().__iter__()

        def pop(self, key: str, default: Any = None) -> Any:
            self._assert_locked()
            return super().pop(key, default)

    memo = LockCheckedMemo({"old-snapshot": {"key": "old-value"}})
    monkeypatch.setattr(planner_authoring_aids, "_AIDS_MEMO", memo)
    monkeypatch.setattr(planner_authoring_aids, "_AIDS_MEMO_MAX", 1)

    def build(_catalog: object) -> dict[str, str]:
        assert not planner_authoring_aids._AIDS_MEMO_LOCK.locked()
        return {"key": "value"}

    monkeypatch.setattr(planner_authoring_aids, "_build_planner_authoring_aids", build)
    catalog: Any = SimpleNamespace(snapshot=SimpleNamespace(snapshot_hash="snapshot"))

    first = planner_authoring_aids.build_planner_authoring_aids(catalog)
    second = planner_authoring_aids.build_planner_authoring_aids(catalog)

    assert first == second == {"key": "value"}
    assert first is not second
    assert dict(memo) == {"snapshot": {"key": "value"}}


@pytest.mark.parametrize("snapshot_hashes", [["same"] * 4, ["one", "two", "three", "four"]])
def test_authoring_aids_concurrent_cold_builds_are_bounded_and_isolated(
    monkeypatch: pytest.MonkeyPatch,
    snapshot_hashes: list[str],
) -> None:
    """Concurrent misses cannot corrupt eviction or share mutable return values."""
    barrier = Barrier(len(snapshot_hashes))
    monkeypatch.setattr(planner_authoring_aids, "_AIDS_MEMO", {})
    monkeypatch.setattr(planner_authoring_aids, "_AIDS_MEMO_MAX", 2)

    def build(catalog: Any) -> dict[str, str]:
        assert not planner_authoring_aids._AIDS_MEMO_LOCK.locked()
        barrier.wait(timeout=60)
        return {"purpose": catalog.snapshot.snapshot_hash}

    monkeypatch.setattr(planner_authoring_aids, "_build_planner_authoring_aids", build)
    catalogs = [SimpleNamespace(snapshot=SimpleNamespace(snapshot_hash=value)) for value in snapshot_hashes]

    with ThreadPoolExecutor(max_workers=len(catalogs)) as executor:
        results = list(executor.map(planner_authoring_aids.build_planner_authoring_aids, catalogs))

    assert [result["purpose"] for result in results] == snapshot_hashes
    assert len(planner_authoring_aids._AIDS_MEMO) <= 2
    assert len({id(result) for result in results}) == len(results)


def _profile_view(tmp_path: Path) -> tuple[PolicyCatalogView, PluginAvailabilitySnapshot]:
    """Live-deployment posture: one OpenRouter LLM operator profile.

    Mirrors ``_operator_profile_view`` in ``test_set_pipeline_candidate.py`` —
    the planner posture where llm nodes are authored via a profile alias.
    """
    from elspeth.web.config import WebSettings
    from elspeth.web.plugin_policy.availability import build_plugin_snapshot
    from elspeth.web.plugin_policy.compiler import compile_web_plugin_policy
    from elspeth.web.plugin_policy.profiles import OperatorProfileRegistry, RuntimeWebPluginConfig

    settings = WebSettings(
        data_dir=tmp_path,
        composer_model="test/planner",
        composer_max_composition_turns=3,
        composer_context_max_prompt_tokens=200_000,
        composer_max_discovery_turns=2,
        composer_timeout_seconds=20.0,
        composer_rate_limit_per_minute=10,
        shareable_link_signing_key=b"\x00" * 32,
        llm_profiles={
            "sonnet": {
                "provider": "openrouter",
                "model": "anthropic/claude-sonnet-4.6",
                "credential_scope": "server",
                "credential_ref": "OPENROUTER_API_KEY",
            }
        },
        default_llm_profile="sonnet",
    )
    runtime = RuntimeWebPluginConfig.from_settings(settings)
    policy = compile_web_plugin_policy(registry=_compiler_manager_with_llm_source(), settings=runtime)
    profiles = OperatorProfileRegistry(policy=policy, settings=runtime)
    catalog = _catalog_with_llm_source()

    class _ServerKeyInventory:
        def has_server_ref(self, name: str) -> bool:
            return name == "OPENROUTER_API_KEY"

        def has_user_ref(self, principal: str, name: str) -> bool:
            return False

        def has_ref(self, principal: str, name: str) -> bool:
            return name == "OPENROUTER_API_KEY"

        def server_generation(self, name: str) -> str | None:
            return "gen-1" if name == "OPENROUTER_API_KEY" else None

        def user_generation(self, principal: str, name: str) -> str | None:
            return None

    snapshot = build_plugin_snapshot(
        policy=policy,
        catalog=catalog,
        profiles=profiles,
        principal_scope="local:authoring-aids-profile",
        secret_inventory=_ServerKeyInventory(),
        generation_key=b"authoring-aids-key",
    )
    return PolicyCatalogView(catalog, snapshot, profiles), snapshot


def _source_only_profile_view(
    tmp_path: Path,
    *,
    content_safety_required: bool = False,
) -> tuple[PolicyCatalogView, PluginAvailabilitySnapshot]:
    """Pre-discovery source profile posture with transform:llm hidden."""
    from elspeth.contracts.plugin_capabilities import ControlMode, PluginCapability
    from elspeth.plugins.infrastructure.discovery import create_dynamic_hookimpl
    from elspeth.plugins.infrastructure.manager import PluginManager
    from elspeth.plugins.sources.llm import LLMSource
    from elspeth.web.catalog.service import CatalogServiceImpl
    from elspeth.web.config import WebSettings
    from elspeth.web.plugin_policy.models import PluginId, WebPluginPolicy
    from elspeth.web.plugin_policy.profiles import OperatorProfileRegistry, RuntimeWebPluginConfig

    manager = PluginManager()
    manager.register_builtin_plugins()
    if all(source.name != "llm" for source in manager.get_sources()):
        manager.register(create_dynamic_hookimpl([LLMSource], "elspeth_get_source"))
    catalog = CatalogServiceImpl(manager)
    settings = WebSettings(
        data_dir=tmp_path,
        composer_model="test/planner",
        composer_max_composition_turns=3,
        composer_context_max_prompt_tokens=200_000,
        composer_max_discovery_turns=2,
        composer_timeout_seconds=20.0,
        composer_rate_limit_per_minute=10,
        shareable_link_signing_key=b"\x00" * 32,
        llm_profiles={
            "sonnet": {
                "provider": "openrouter",
                "model": "anthropic/claude-sonnet-4.6",
                "credential_scope": "server",
                "credential_ref": "OPENROUTER_API_KEY",
            }
        },
        default_llm_profile="sonnet",
    )
    runtime = RuntimeWebPluginConfig.from_settings(settings)
    policy = WebPluginPolicy.create(
        required=frozenset(),
        configured_optional=frozenset(),
        preferences=(),
        control_modes=(),
        plugin_code_identities=(),
    )
    profiles = OperatorProfileRegistry(policy=policy, settings=runtime)
    transform_llm = PluginId("transform", "llm")
    available = frozenset(
        {
            *(PluginId("source", item.name) for item in catalog.list_sources()),
            *(PluginId("transform", item.name) for item in catalog.list_transforms()),
            *(PluginId("sink", item.name) for item in catalog.list_sinks()),
        }
        - {transform_llm}
    )
    source_llm = PluginId("source", "llm")
    selected = tuple(
        (
            capability,
            (
                PluginId("transform", "aws_bedrock_content_safety")
                if capability is PluginCapability.CONTENT_SAFETY and content_safety_required
                else source_llm
                if capability is PluginCapability.LLM
                else None
            ),
        )
        for capability in PluginCapability
    )
    control_modes = ((PluginCapability.CONTENT_SAFETY, ControlMode.REQUIRED),) if content_safety_required else ()
    snapshot = PluginAvailabilitySnapshot.create(
        policy_hash="source-only-policy",
        principal_scope="local:source-only",
        available=available,
        unavailable=(),
        selected=selected,
        usable_profile_aliases=((source_llm, ("sonnet",)),),
        selected_profile_aliases=((source_llm, "sonnet"),),
        binding_generation_fingerprint="source-only-bindings",
        control_modes=control_modes,
    )
    return PolicyCatalogView(catalog, snapshot, profiles), snapshot


def _guardrail_profile_view(
    tmp_path: Path,
    *,
    control_mode: str = "required",
) -> tuple[PolicyCatalogView, PluginAvailabilitySnapshot]:
    """Control-required posture: LLM profile plus both Bedrock Guardrail profiles.

    Mirrors the AWS scenario module, which authorizes the two Bedrock controls,
    sets both control modes to ``required``, and binds each to an operator-owned
    Guardrail behind an opaque alias.
    """
    from elspeth.contracts.plugin_capabilities import ControlMode, PluginCapability
    from elspeth.plugins.transforms.aws.guardrail_profiles import BedrockGuardrailProfileSettings
    from elspeth.web.config import WebSettings
    from elspeth.web.plugin_policy.availability import build_plugin_snapshot
    from elspeth.web.plugin_policy.compiler import compile_web_plugin_policy
    from elspeth.web.plugin_policy.profiles import OperatorProfileRegistry, RuntimeWebPluginConfig

    settings = WebSettings(
        data_dir=tmp_path,
        composer_model="test/planner",
        composer_max_composition_turns=3,
        composer_context_max_prompt_tokens=200_000,
        composer_max_discovery_turns=2,
        composer_timeout_seconds=20.0,
        composer_rate_limit_per_minute=10,
        shareable_link_signing_key=b"\x00" * 32,
        llm_profiles={
            "sonnet": {
                "provider": "openrouter",
                "model": "anthropic/claude-sonnet-4.6",
                "credential_scope": "server",
                "credential_ref": "OPENROUTER_API_KEY",
            }
        },
        default_llm_profile="sonnet",
        plugin_allowlist=("transform:aws_bedrock_prompt_shield", "transform:aws_bedrock_content_safety"),
        plugin_preferences={
            PluginCapability.PROMPT_SHIELD: ("transform:aws_bedrock_prompt_shield",),
            PluginCapability.CONTENT_SAFETY: ("transform:aws_bedrock_content_safety",),
        },
        plugin_control_modes={
            PluginCapability.PROMPT_SHIELD: ControlMode(control_mode),
            PluginCapability.CONTENT_SAFETY: ControlMode(control_mode),
        },
        bedrock_guardrail_profiles=(
            BedrockGuardrailProfileSettings(
                alias="prompt-approved",
                plugin="aws_bedrock_prompt_shield",
                guardrail_identifier="operatorpromptguardrail",
                guardrail_version="1",
                region="ap-southeast-2",
            ),
            BedrockGuardrailProfileSettings(
                alias="content-approved",
                plugin="aws_bedrock_content_safety",
                guardrail_identifier="operatorcontentguardrail",
                guardrail_version="1",
                region="ap-southeast-2",
            ),
        ),
        bedrock_guardrail_default_profiles={
            "aws_bedrock_prompt_shield": "prompt-approved",
            "aws_bedrock_content_safety": "content-approved",
        },
    )
    runtime = RuntimeWebPluginConfig.from_settings(settings)
    policy = compile_web_plugin_policy(registry=_compiler_manager_with_llm_source(), settings=runtime)
    profiles = OperatorProfileRegistry(policy=policy, settings=runtime)
    catalog = _catalog_with_llm_source()

    class _ServerKeyInventory:
        def has_server_ref(self, name: str) -> bool:
            return name == "OPENROUTER_API_KEY"

        def has_user_ref(self, principal: str, name: str) -> bool:
            return False

        def has_ref(self, principal: str, name: str) -> bool:
            return name == "OPENROUTER_API_KEY"

        def server_generation(self, name: str) -> str | None:
            return "gen-1" if name == "OPENROUTER_API_KEY" else None

        def user_generation(self, principal: str, name: str) -> str | None:
            return None

    snapshot = build_plugin_snapshot(
        policy=policy,
        catalog=catalog,
        profiles=profiles,
        principal_scope="local:authoring-aids-guardrail",
        secret_inventory=_ServerKeyInventory(),
        generation_key=b"authoring-aids-key",
    )
    return PolicyCatalogView(catalog, snapshot, profiles), snapshot


def _direct_control_view(
    tmp_path: Path,
    *,
    control_mode: str = "required",
) -> tuple[PolicyCatalogView, PluginAvailabilitySnapshot]:
    """Control posture with NO operator profile aliases for the controls.

    The Azure safety plugins are USER_CONFIGURABLE_WITH_POLICY: selected and
    available (their credential is in the inventory) but carrying zero
    operator profile aliases — the direct-configuration deployment shape.
    """
    from elspeth.contracts.plugin_capabilities import ControlMode, PluginCapability
    from elspeth.web.config import WebSettings
    from elspeth.web.plugin_policy.availability import build_plugin_snapshot
    from elspeth.web.plugin_policy.compiler import compile_web_plugin_policy
    from elspeth.web.plugin_policy.profiles import OperatorProfileRegistry, RuntimeWebPluginConfig

    settings = WebSettings(
        data_dir=tmp_path,
        composer_model="test/planner",
        composer_max_composition_turns=3,
        composer_context_max_prompt_tokens=200_000,
        composer_max_discovery_turns=2,
        composer_timeout_seconds=20.0,
        composer_rate_limit_per_minute=10,
        shareable_link_signing_key=b"\x00" * 32,
        llm_profiles={
            "sonnet": {
                "provider": "openrouter",
                "model": "anthropic/claude-sonnet-4.6",
                "credential_scope": "server",
                "credential_ref": "OPENROUTER_API_KEY",
            }
        },
        default_llm_profile="sonnet",
        plugin_allowlist=("transform:azure_prompt_shield", "transform:azure_content_safety"),
        plugin_preferences={
            PluginCapability.PROMPT_SHIELD: ("transform:azure_prompt_shield",),
            PluginCapability.CONTENT_SAFETY: ("transform:azure_content_safety",),
        },
        plugin_control_modes={
            PluginCapability.PROMPT_SHIELD: ControlMode(control_mode),
            PluginCapability.CONTENT_SAFETY: ControlMode(control_mode),
        },
    )
    runtime = RuntimeWebPluginConfig.from_settings(settings)
    policy = compile_web_plugin_policy(registry=_compiler_manager_with_llm_source(), settings=runtime)
    profiles = OperatorProfileRegistry(policy=policy, settings=runtime)
    catalog = _catalog_with_llm_source()

    class _ServerKeyInventory:
        _names = frozenset({"OPENROUTER_API_KEY", "AZURE_CONTENT_SAFETY_KEY"})

        def has_server_ref(self, name: str) -> bool:
            return name in self._names

        def has_user_ref(self, principal: str, name: str) -> bool:
            return False

        def has_ref(self, principal: str, name: str) -> bool:
            return name in self._names

        def server_generation(self, name: str) -> str | None:
            return "gen-1" if name in self._names else None

        def user_generation(self, principal: str, name: str) -> str | None:
            return None

    snapshot = build_plugin_snapshot(
        policy=policy,
        catalog=catalog,
        profiles=profiles,
        principal_scope="local:authoring-aids-direct-control",
        secret_inventory=_ServerKeyInventory(),
        generation_key=b"authoring-aids-key",
    )
    return PolicyCatalogView(catalog, snapshot, profiles), snapshot


def _session_with_user_message(content: str) -> tuple[Any, str, str, str]:
    """Session + user chat message whose text contains ``content`` verbatim."""
    engine = create_session_engine(
        "sqlite:///:memory:",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    initialize_session_schema(engine)
    with engine.begin() as conn:
        ensure_test_identity(conn, identity_id="authoring-aids-user")
    session_id = str(uuid4())
    message_id = str(uuid4())
    message_content = f"Use this exact content:\n{content}"
    now = datetime.now(UTC)
    with engine.begin() as conn:
        conn.execute(
            insert(sessions_table).values(
                id=session_id,
                user_id="authoring-aids-user",
                auth_provider_type="local",
                title="authoring aids exemplar validation",
                created_at=now,
                updated_at=now,
            )
        )
        conn.execute(
            insert(chat_messages_table).values(
                id=message_id,
                session_id=session_id,
                role="user",
                content=message_content,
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
    return engine, session_id, message_id, message_content


def _custody_context(
    tmp_path: Path,
    content: str,
    *,
    view: PolicyCatalogView | None = None,
    snapshot: PluginAvailabilitySnapshot | None = None,
) -> ToolContext:
    if view is None or snapshot is None:
        view, snapshot = _trained_view()
    engine, session_id, message_id, message_content = _session_with_user_message(content)
    return ToolContext(
        catalog=view,
        plugin_snapshot=snapshot,
        data_dir=str(tmp_path),
        session_engine=engine,
        session_id=session_id,
        user_message_id=message_id,
        user_message_content=message_content,
    )


def _create_real_blob(tmp_path: Path, *, filename: str, mime_type: str, content: str) -> tuple[str, ToolContext]:
    """Create a session blob through the real tool and return (blob_id, context)."""
    view, snapshot = _trained_view()
    engine, session_id, message_id, message_content = _session_with_user_message(content)
    (tmp_path / "blobs").mkdir(exist_ok=True)
    context = ToolContext(
        catalog=view,
        plugin_snapshot=snapshot,
        data_dir=str(tmp_path),
        session_engine=engine,
        session_id=session_id,
        user_message_id=message_id,
        user_message_content=message_content,
    )
    with fenced_operation_context(engine, session_id) as operation:
        result = _dispatch_tool(
            "create_blob",
            {"filename": filename, "mime_type": mime_type, "content": content},
            _empty_state(),
            view,
            plugin_snapshot=snapshot,
            data_dir=str(tmp_path),
            session_engine=engine,
            session_id=session_id,
            user_message_id=message_id,
            user_message_content=message_content,
            effect_origin=effect_binder(engine, operation, "create_blob", message_id),
            session_operation_context=operation,
            session_operation_authority=SQLiteLocalSessionOperationAuthority(engine),
        )
    assert result.success is True, result.to_dict()
    return result.data["blob_id"], context


class TestSourceCustodyExemplar:
    def test_inline_blob_exemplar_validates_through_the_real_candidate_builder(self, tmp_path: Path) -> None:
        """The exact inline-custody exemplar bytes the prompt carries must build."""
        view, _snapshot = _trained_view()
        args = source_custody_exemplar_args(view)
        assert args is not None
        content = args["source"]["inline_blob"]["content"]
        context = _custody_context(tmp_path, content)

        candidate = build_set_pipeline_candidate(args, _empty_state(), context)

        rejection = None if candidate.acceptable else candidate.result.validation.errors[0].message
        assert candidate.acceptable is True, f"inline custody exemplar rejected: {rejection}"

    def test_existing_blob_exemplar_validates_with_a_real_session_blob(self, tmp_path: Path) -> None:
        """The blob_id binding exemplar must build once given a tool-returned id."""
        view, _snapshot = _trained_view()
        placeholder_args = source_custody_exemplar_args(view, blob_id=PLACEHOLDER_BLOB_ID)
        assert placeholder_args is not None
        inline_args = source_custody_exemplar_args(view)
        assert inline_args is not None
        blob_id, context = _create_real_blob(
            tmp_path,
            filename=inline_args["source"]["inline_blob"]["filename"],
            mime_type=inline_args["source"]["inline_blob"]["mime_type"],
            content=inline_args["source"]["inline_blob"]["content"],
        )
        args = source_custody_exemplar_args(view, blob_id=blob_id)
        assert args is not None

        assert context.session_engine is not None and context.session_id is not None
        with fenced_operation_context(context.session_engine, context.session_id) as operation:
            candidate = build_set_pipeline_candidate(
                args,
                _empty_state(),
                replace(
                    context,
                    session_operation_context=operation,
                    session_operation_authority=SQLiteLocalSessionOperationAuthority(context.session_engine),
                ),
            )

        rejection = None if candidate.acceptable else candidate.result.validation.errors[0].message
        assert candidate.acceptable is True, f"existing-blob exemplar rejected: {rejection}"
        # Single-source contract: only the binding differs between the two
        # variants the prompt shows; everything downstream is byte-identical.
        assert {key: value for key, value in args.items() if key != "source"} == {
            key: value for key, value in placeholder_args.items() if key != "source"
        }
        assert placeholder_args["source"]["blob_id"] == PLACEHOLDER_BLOB_ID

    def test_exemplar_variants_differ_only_in_the_custody_binding(self) -> None:
        view, _snapshot = _trained_view()
        inline_args = source_custody_exemplar_args(view)
        blob_args = source_custody_exemplar_args(view, blob_id=PLACEHOLDER_BLOB_ID)
        assert inline_args is not None and blob_args is not None

        assert "inline_blob" in inline_args["source"]
        assert "blob_id" not in inline_args["source"]
        assert "blob_id" in blob_args["source"]
        assert "inline_blob" not in blob_args["source"]
        # Neither variant authors custody-owned fields by hand.
        for variant in (inline_args, blob_args):
            assert "path" not in variant["source"]["options"]
            assert "blob_ref" not in variant["source"]["options"]
            assert variant["source"]["options"]["schema"]["mode"]
            assert variant["source"]["on_validation_failure"]


def _assert_operator_ruled_topology(args: dict[str, Any]) -> None:
    """Structural invariants BOTH exemplar variants must satisfy.

    Gate condition True / routes true,false -> fork / fork_to two branches;
    one branch transform per fork branch; coalesce branches keyed by FORK
    BRANCH NAME with values naming each branch's arriving connection;
    require_all / union; no on_success on the coalesce; downstream consumes
    the coalesce id and routes to the sink.
    """
    nodes = {node["id"]: node for node in args["nodes"]}
    gates = [node for node in nodes.values() if node["node_type"] == "gate"]
    coalesces = [node for node in nodes.values() if node["node_type"] == "coalesce"]
    assert len(gates) == 1 and len(coalesces) == 1
    gate, coalesce = gates[0], coalesces[0]
    assert gate["condition"] == "True"
    assert gate["on_error"] == "discard"
    assert set(gate["routes"]) == {"true", "false"}
    assert set(gate["routes"].values()) == {"fork"}
    assert len(gate["fork_to"]) == 2
    branch_nodes = [node for node in nodes.values() if node.get("input") in gate["fork_to"]]
    assert len(branch_nodes) == 2
    assert {node["input"] for node in branch_nodes} == set(gate["fork_to"])
    assert all(node["node_type"] == "transform" for node in branch_nodes)
    assert set(coalesce["branches"]) == set(gate["fork_to"])
    assert set(coalesce["branches"].values()) == {node["on_success"] for node in branch_nodes}
    assert coalesce["policy"] == "require_all"
    assert coalesce["merge"] == "union"
    assert "on_success" not in coalesce
    # Downstream cleanup consumes the coalesce's own node id.
    cleanup = next(node for node in nodes.values() if node.get("input") == coalesce["id"])
    assert cleanup["node_type"] == "transform"
    assert cleanup["on_success"] == args["outputs"][0]["sink_name"]


class TestForkCoalesceExemplar:
    def test_llm_exemplar_teaches_source_to_target_mapping_direction(self, tmp_path: Path) -> None:
        """At least one rename key is an arriving LLM response field.

        Identity-only mappings are direction-blind: they let an author reverse
        ``source -> target`` without any visible difference.  The worked LLM
        exemplar must keep a real rename whose key is produced by an LLM arm
        and whose value is the tidied output name (elspeth-d4ae04b374).
        """
        view, _snapshot = _profile_view(tmp_path)
        args = fork_coalesce_exemplar_args(view)
        assert args is not None

        llm_response_fields = {node["options"]["response_field"] for node in args["nodes"] if node.get("plugin") == "llm"}
        cleanup = next(node for node in args["nodes"] if node.get("plugin") == "field_mapper")
        renames = {source: target for source, target in cleanup["options"]["mapping"].items() if source != target}

        assert renames
        assert set(renames) <= llm_response_fields
        assert set(renames.values()).isdisjoint(llm_response_fields)

    def test_fork_coalesce_exemplar_validates_under_the_live_profile_posture(self, tmp_path: Path) -> None:
        """The exemplar builds with derived producer and authored consumer contracts."""
        (tmp_path / "outputs").mkdir(exist_ok=True)
        view, snapshot = _profile_view(tmp_path)
        args = fork_coalesce_exemplar_args(view)
        assert args is not None
        content = args["source"]["inline_blob"]["content"]
        context = _custody_context(tmp_path, content, view=view, snapshot=snapshot)

        candidate = build_set_pipeline_candidate(args, _empty_state(), context)

        rejection = None if candidate.acceptable else candidate.result.validation.errors[0].message
        assert candidate.acceptable is True, f"fork/coalesce exemplar rejected: {rejection}"
        state = candidate.result.updated_state
        coalesce = next(node for node in state.nodes if node.node_type == "coalesce")
        cleanup = next(node for node in state.nodes if node.plugin == "field_mapper")
        output = state.outputs[0]

        # The structural node contributes no authored producer claim. Its
        # require-all/union guarantees are instead derived from branch plugin
        # contracts, and validate() proves those guarantees satisfy the
        # cleanup's declared input contract.
        assert coalesce.options == {}
        branch_output_fields = {node.options["response_field"] for node in state.nodes if node.plugin == "llm"}
        assert branch_output_fields <= set(cleanup.options["schema"]["guaranteed_fields"])
        assert state.validate().is_valid

        # Exact emitted shape remains planner-authored at the consumer seam.
        assert cleanup.options["select_only"] is True
        assert output.options["schema"]["mode"] == "fixed"
        sink_fields = [field.partition(":")[0] for field in output.options["schema"]["fields"]]
        assert sink_fields == list(cleanup.options["mapping"].values())

    def test_fork_coalesce_exemplar_has_the_operator_ruled_topology(self, tmp_path: Path) -> None:
        """Two separate LLM transform nodes + coalesce merge — never a queries map."""
        view, _snapshot = _profile_view(tmp_path)
        args = fork_coalesce_exemplar_args(view)
        assert args is not None

        _assert_operator_ruled_topology(args)
        nodes = {node["id"]: node for node in args["nodes"]}
        llms = [node for node in nodes.values() if node.get("plugin") == "llm"]
        gate = next(node for node in nodes.values() if node["node_type"] == "gate")
        assert len(llms) == 2
        # One llm per fork branch, each with its own prompt and output field.
        assert {llm["input"] for llm in llms} == set(gate["fork_to"])
        assert len({llm["options"]["prompt_template"] for llm in llms}) == 2
        assert len({llm["options"]["response_field"] for llm in llms}) == 2
        assert all("queries" not in llm["options"] for llm in llms)

    def test_field_mapper_exemplar_teaches_source_to_target_rename_direction(self, tmp_path: Path) -> None:
        """A real rename keeps mapping direction visible across both contracts."""
        view, _snapshot = _profile_view(tmp_path)
        args = fork_coalesce_exemplar_args(view)
        assert args is not None

        cleanup = next(node for node in args["nodes"] if node.get("plugin") == "field_mapper")
        mapping = cleanup["options"]["mapping"]
        assert mapping["sentiment"] == "ticket_sentiment"
        assert any(source != target for source, target in mapping.items())

        input_guarantees = set(cleanup["options"]["schema"]["guaranteed_fields"])
        sink_fields = {field.partition(":")[0].strip() for field in args["outputs"][0]["options"]["schema"]["fields"]}
        assert input_guarantees == set(mapping)
        assert sink_fields == set(mapping.values())

    def test_forked_exemplar_still_builds_with_controls_inserted(self, tmp_path: Path) -> None:
        """Inserting the control nodes must not break the exemplar's topology.

        Scope: this proves the bytes still construct a valid pipeline with four
        controls spliced into the two branch chains. Completion validation is
        checked separately below.
        """
        (tmp_path / "outputs").mkdir(exist_ok=True)
        view, snapshot = _guardrail_profile_view(tmp_path)
        args = fork_coalesce_exemplar_args(view)
        assert args is not None
        content = args["source"]["inline_blob"]["content"]
        context = _custody_context(tmp_path, content, view=view, snapshot=snapshot)

        candidate = build_set_pipeline_candidate(args, _empty_state(), context)

        rejection = None if candidate.acceptable else candidate.result.validation.errors[0].message
        assert candidate.acceptable is True, f"control-required fork exemplar rejected: {rejection}"

    def test_selected_controls_are_wired_into_the_forked_llm_exemplar(self, tmp_path: Path) -> None:
        """Each model branch carries its own adjacent input and output controls."""
        view, _snapshot = _guardrail_profile_view(tmp_path)
        args = fork_coalesce_exemplar_args(view)
        assert args is not None

        nodes = {node["id"]: node for node in args["nodes"]}
        llms = [node for node in nodes.values() if node.get("plugin") == "llm"]
        assert len(llms) == 2
        coalesce = next(node for node in nodes.values() if node["node_type"] == "coalesce")

        shields = {node["id"]: node for node in nodes.values() if node.get("plugin") == "aws_bedrock_prompt_shield"}
        safeties = {node["id"]: node for node in nodes.values() if node.get("plugin") == "aws_bedrock_content_safety"}
        assert len(shields) == len(safeties) == 2
        for llm in llms:
            shield = shields[f"shield_{llm['id']}"]
            safety = safeties[f"screen_{llm['id']}"]
            assert llm["input"] == shield["on_success"]
            assert set(shield["options"]["fields"]) == {"ticket_id", "body"}
            assert safety["input"] == llm["on_success"]
            assert safety["options"]["fields"] == [llm["options"]["response_field"]]
            assert safety["on_success"] in coalesce["branches"].values()
        cleanup = next(node for node in nodes.values() if node.get("plugin") == "field_mapper")
        assert cleanup["input"] == coalesce["id"]

        # Operator-owned bindings stay behind the alias — never modelled inline.
        for control in (*shields.values(), *safeties.values()):
            assert control["options"]["profile"] in {"prompt-approved", "content-approved"}
            assert "guardrail_identifier" not in control["options"]
            assert "guardrail_version" not in control["options"]

    def test_forked_exemplar_passes_required_control_coverage_at_completion(self, tmp_path: Path) -> None:
        """The accepted exemplar clears completion validation with local controls."""
        (tmp_path / "outputs").mkdir(exist_ok=True)
        view, snapshot = _guardrail_profile_view(tmp_path)
        args = fork_coalesce_exemplar_args(view)
        assert args is not None
        content = args["source"]["inline_blob"]["content"]
        context = _custody_context(tmp_path, content, view=view, snapshot=snapshot)

        candidate = build_set_pipeline_candidate(args, _empty_state(), context)
        assert candidate.acceptable is True, candidate.result.validation.errors[0].message

        result = view.validate_authored_state(candidate.result.updated_state)
        coverage = [finding for finding in result.findings if finding.stage == "required_control_coverage"]
        assert coverage == [], [finding.message for finding in coverage]

    def test_recommended_controls_remain_advisory_and_do_not_mutate_the_exemplar(self, tmp_path: Path) -> None:
        view, _snapshot = _guardrail_profile_view(tmp_path, control_mode="recommend")
        args = fork_coalesce_exemplar_args(view)
        assert args is not None

        plugins = {node.get("plugin") for node in args["nodes"]}
        assert "aws_bedrock_prompt_shield" not in plugins
        assert "aws_bedrock_content_safety" not in plugins

        aids = build_planner_authoring_aids(view)
        rendered = "\n".join(aids["prompt_shield"]["rules"])
        assert "Put aws_bedrock_prompt_shield directly before each llm" in rendered
        assert "without asking" in rendered
        assert "required, not advisory" not in rendered
        assert "content_safety" not in aids

    def test_required_controls_without_profile_aliases_are_still_wired_into_the_exemplar(self, tmp_path: Path) -> None:
        """Zero profile aliases must not drop a REQUIRED control from the exemplar.

        A selected control can be usable without operator profile aliases
        (direct user-configurable plugins such as the Azure safety pair).
        Omitting the control nodes taught exactly the uncovered fork this
        deployment's required-control-coverage validator rejects. The
        alias-less form authors the control directly: no ``profile`` option,
        the credential wired as the supported inline ``secret_ref`` marker,
        and the remaining required service bindings left for the deployment.
        """
        view, _snapshot = _direct_control_view(tmp_path)
        args = fork_coalesce_exemplar_args(view)
        assert args is not None

        nodes = {node["id"]: node for node in args["nodes"]}
        llms = [node for node in nodes.values() if node.get("plugin") == "llm"]
        shields = {node["id"]: node for node in nodes.values() if node.get("plugin") == "azure_prompt_shield"}
        safeties = {node["id"]: node for node in nodes.values() if node.get("plugin") == "azure_content_safety"}
        assert len(llms) == len(shields) == len(safeties) == 2
        for llm in llms:
            assert llm["input"] == shields[f"shield_{llm['id']}"]["on_success"]
            assert safeties[f"screen_{llm['id']}"]["input"] == llm["on_success"]

        for control in (*shields.values(), *safeties.values()):
            assert "profile" not in control["options"]
            assert "endpoint" not in control["options"]
            assert control["options"]["fields"]
            assert control["options"]["api_key"] == {"secret_ref": "AZURE_CONTENT_SAFETY_KEY"}
        # Effective blocking posture — all-6 thresholds are a coverage no-op.
        assert all(any(value < 6 for value in safety["options"]["thresholds"].values()) for safety in safeties.values())


class TestGateRoutingExemplar:
    def test_exemplar_routes_boolean_results_to_two_sinks_and_failed_rows_to_a_third(self, tmp_path: Path) -> None:
        (tmp_path / "outputs").mkdir(exist_ok=True)
        view, snapshot = _trained_view()
        args = planner_authoring_aids.gate_routing_exemplar_args(view)
        assert args is not None
        content = args["source"]["inline_blob"]["content"]
        context = _custody_context(tmp_path, content, view=view, snapshot=snapshot)

        candidate = build_set_pipeline_candidate(args, _empty_state(), context)

        rejection = None if candidate.acceptable else candidate.result.validation.errors[0].message
        assert candidate.acceptable is True, f"gate routing exemplar rejected: {rejection}"
        (gate,) = args["nodes"]
        assert gate["node_type"] == "gate"
        assert set(gate["routes"]) == {"true", "false"}
        declared_sinks = {output["sink_name"] for output in args["outputs"]}
        assert set(gate["routes"].values()) == {"freight", "courier"}
        assert gate["on_error"] == "unroutable"
        assert declared_sinks == {"freight", "courier", "unroutable"}
        # The compared field is typed at the source, and the storage binding is
        # custody's: inline_blob sits beside options and no path is authored.
        source = args["source"]
        assert "weight_kg: int" in source["options"]["schema"]["fields"]
        # A flexible source feeding fixed sinks validates and then fails at run
        # time on any undeclared column, so the exemplar is closed on both sides.
        assert source["options"]["schema"]["mode"] == "fixed"
        assert "path" not in source["options"]
        assert "inline_blob" not in source["options"]
        assert "interpretation_requirements" not in source["options"]
        assert all(output["options"]["schema"]["mode"] == "fixed" for output in args["outputs"])

    def test_a_non_boolean_label_pair_on_the_same_gate_is_rejected(self, tmp_path: Path) -> None:
        """Negative control: the validator the exemplar passes does enforce the taught labels."""
        (tmp_path / "outputs").mkdir(exist_ok=True)
        view, snapshot = _trained_view()
        args = planner_authoring_aids.gate_routing_exemplar_args(view)
        assert args is not None
        args["nodes"][0]["routes"] = {"heavy": "freight", "light": "courier"}
        content = args["source"]["inline_blob"]["content"]
        context = _custody_context(tmp_path, content, view=view, snapshot=snapshot)

        candidate = build_set_pipeline_candidate(args, _empty_state(), context)

        assert candidate.acceptable is False

    def test_a_discard_route_is_accepted_as_the_rules_say(self, tmp_path: Path) -> None:
        (tmp_path / "outputs").mkdir(exist_ok=True)
        view, snapshot = _trained_view()
        args = planner_authoring_aids.gate_routing_exemplar_args(view)
        assert args is not None
        args["nodes"][0]["routes"] = {"true": "freight", "false": "discard"}
        args["outputs"] = [output for output in args["outputs"] if output["sink_name"] != "courier"]
        content = args["source"]["inline_blob"]["content"]
        context = _custody_context(tmp_path, content, view=view, snapshot=snapshot)

        candidate = build_set_pipeline_candidate(args, _empty_state(), context)

        rejection = None if candidate.acceptable else candidate.result.validation.errors[0].message
        assert candidate.acceptable is True, f"discard route rejected: {rejection}"
        rendered = " ".join(planner_authoring_aids._GATE_ROUTING_RULES)
        assert "a sink_name, a downstream node's input connection, fork, or discard" in rendered
        assert "For text, use the returned labels" in rendered
        assert "Supply fork_to with all branch names exactly when a route targets fork" in rendered

    @pytest.mark.parametrize("generated", [True, False])
    def test_the_server_stages_the_saved_source_on_both_binds(self, tmp_path: Path, generated: bool) -> None:
        """The skill's claim about an authored invented_source row, exercised on both binds."""
        (tmp_path / "outputs").mkdir(exist_ok=True)
        view, snapshot = _trained_view()
        args = planner_authoring_aids.gate_routing_exemplar_args(view)
        assert args is not None
        content = args["source"]["inline_blob"]["content"]
        args["source"]["options"]["interpretation_requirements"] = [
            {"kind": "invented_source", "user_term": "my_rows", "draft": "I made these"}
        ]
        # Content absent from the user's message is planner-generated; content
        # the message carries is the user's own, bound verbatim.
        context = _custody_context(tmp_path, "Please make up a few parcels." if generated else content, view=view, snapshot=snapshot)
        if generated:
            # A generated bind records which model authored the bytes.
            context = replace(
                context,
                composer_model_identifier="test-model",
                composer_model_version="test-version",
                composer_provider="test-provider",
                composer_skill_hash="0" * 64,
                tool_arguments_hash="1" * 64,
            )

        candidate = build_set_pipeline_candidate(args, _empty_state(), context)

        assert candidate.acceptable is True
        (row,) = candidate.result.updated_state.sources["source"].options["interpretation_requirements"]
        assert row["kind"] == "invented_source"
        assert row["status"] == "pending"
        assert row["user_term"] == "inline_source_data"
        assert row["draft"] == content
        aids = build_planner_authoring_aids(view)
        for section in ("source_custody", "review_registry"):
            assert "rows you saved" in " ".join(aids[section]["rules"])

    def test_authoring_aids_publish_gate_routing_rules_and_exemplar(self) -> None:
        view, _snapshot = _trained_view()
        payload = build_planner_authoring_aids(view)

        assert payload["gate_routing"]["set_pipeline_exemplar"] == {"pipeline": planner_authoring_aids.gate_routing_exemplar_args(view)}
        rendered = " ".join(payload["gate_routing"]["rules"])
        assert "'true' and 'false'" in rendered
        assert "Sinks never coerce" in rendered

    def test_exemplar_is_disjoint_from_the_threshold_acceptance_domain(self) -> None:
        """The exemplar teaches the wiring, not the answer to a routing acceptance case."""
        view, _snapshot = _trained_view()
        rendered = json.dumps(planner_authoring_aids.gate_routing_exemplar_args(view)).lower()

        for token in ("amount", "1000", "order", "approved", "high_value", "low_value"):
            assert token not in rendered, f"acceptance-domain token {token!r} in gate routing exemplar"


class TestForkRowUnionExemplar:
    def test_exemplar_validates_and_teaches_the_row_union_contract(self, tmp_path: Path) -> None:
        (tmp_path / "outputs").mkdir(exist_ok=True)
        view, snapshot = _trained_view()
        args = planner_authoring_aids.fork_row_union_exemplar_args(view)
        assert args is not None
        content = args["source"]["inline_blob"]["content"]
        context = _custody_context(tmp_path, content, view=view, snapshot=snapshot)

        candidate = build_set_pipeline_candidate(args, _empty_state(), context)

        rejection = None if candidate.acceptable else candidate.result.validation.errors[0].message
        assert candidate.acceptable is True, f"fork/row_union exemplar rejected: {rejection}"
        nodes = {node["id"]: node for node in args["nodes"]}
        gate = next(node for node in nodes.values() if node["node_type"] == "gate")
        assert gate["on_error"] == "discard"
        union = next(node for node in nodes.values() if node["node_type"] == "row_union")
        branch_nodes = [node for node in nodes.values() if node.get("input") in gate["fork_to"]]
        assert set(union["branches"]) == set(gate["fork_to"])
        assert set(union["branches"].values()) == {node["on_success"] for node in branch_nodes}
        assert union["input"] == next(iter(union["branches"].values()))
        assert union["on_success"] == "unioned_rows"
        assert union["timeout_seconds"] > 0
        assert "plugin" not in union
        assert "policy" not in union
        assert "merge" not in union

    def test_exemplar_carries_a_non_discard_failure_route_to_a_declared_sink(self) -> None:
        """elspeth-0aace271b4 I2: the aids corpus must not be a discard monoculture.

        Before this exemplar, every failure edge in every worked exemplar was
        'discard' (15/15), teaching silent row loss as the house style. This
        pins the one retention-shaped counter-exemplar: a transform on_error
        naming a sink that the same exemplar declares in outputs.
        """
        view, _snapshot = _trained_view()
        args = planner_authoring_aids.fork_row_union_exemplar_args(view)
        assert args is not None
        declared_sinks = {output["sink_name"] for output in args["outputs"]}
        non_discard_routes = {node["on_error"] for node in args["nodes"] if "on_error" in node and node["on_error"] != "discard"}
        assert non_discard_routes, "row_union exemplar lost its non-discard failure route"
        assert non_discard_routes <= declared_sinks

    def test_authoring_aids_publish_row_union_rules_and_exemplar(self) -> None:
        view, _snapshot = _trained_view()
        payload = build_planner_authoring_aids(view)

        assert payload["fork_row_union"]["set_pipeline_exemplar"] == {"pipeline": planner_authoring_aids.fork_row_union_exemplar_args(view)}
        rendered = " ".join(payload["fork_row_union"]["rules"])
        assert "require_all" in rendered
        assert "N-to-N" in rendered
        assert "first branch" in rendered

    def test_select_only_exemplars_cover_distinct_fixed_sink_contracts(self) -> None:
        """Every taught whitelist visibly preserves its downstream required fields."""
        trained_view, _trained_snapshot = _trained_view()
        fork_args = fork_coalesce_exemplar_args(trained_view)
        union_args = planner_authoring_aids.fork_row_union_exemplar_args(trained_view)
        assert fork_args is not None and union_args is not None

        sink_contracts: list[set[str]] = []
        for args in (fork_args, union_args):
            cleanup = next(node for node in args["nodes"] if node.get("plugin") == "field_mapper")
            sink_schema = args["outputs"][0]["options"]["schema"]
            assert sink_schema["mode"] == "fixed"
            required_fields = {field.partition(":")[0].strip() for field in sink_schema["fields"]}
            assert required_fields
            assert required_fields <= set(cleanup["options"]["mapping"].values())
            assert set(cleanup["options"]["mapping"]) <= set(cleanup["options"]["schema"]["guaranteed_fields"])
            sink_contracts.append(required_fields)

        assert sink_contracts[0] != sink_contracts[1]

    def test_alias_less_control_exemplar_validates_through_the_real_candidate_builder(self, tmp_path: Path) -> None:
        """Required service bindings stay open until the deployment supplies them."""
        from elspeth.web.composer.tools.generation import build_validation_guidance

        (tmp_path / "outputs").mkdir(exist_ok=True)
        view, snapshot = _direct_control_view(tmp_path)
        args = fork_coalesce_exemplar_args(view)
        assert args is not None
        content = args["source"]["inline_blob"]["content"]
        context = _custody_context(tmp_path, content, view=view, snapshot=snapshot)

        candidate = build_set_pipeline_candidate(args, _empty_state(), context)
        assert candidate.acceptable is False
        option_errors = [error for error in candidate.result.validation.errors if error.error_code == "plugin_options_invalid"]
        assert len(option_errors) == 4
        assert all(error.component == "rejected_mutation" for error in option_errors)
        assert all("endpoint: Field required" in error.message for error in option_errors)
        assert all(
            name in " ".join(error.message for error in option_errors)
            for name in ("shield_assess_sentiment", "screen_assess_sentiment", "shield_assess_urgency", "screen_assess_urgency")
        ), [(error.component, error.error_code, error.message) for error in candidate.result.validation.errors]

        for node in args["nodes"]:
            if node.get("plugin") in {"azure_prompt_shield", "azure_content_safety"}:
                node["options"]["endpoint"] = AZURE_SAFETY_OPTIONS["endpoint"]
        completed = build_set_pipeline_candidate(args, _empty_state(), context)
        assert completed.acceptable is True

        shield = next(node for node in args["nodes"] if node.get("plugin") == "azure_prompt_shield")
        shield["options"]["endpoint"] = min(SHIELD_SAMPLE_CONNECTION_VALUES)
        sample_candidate = build_set_pipeline_candidate(args, _empty_state(), context)
        assert sample_candidate.acceptable is False
        guidance = build_validation_guidance(error.error_code for error in sample_candidate.result.validation.errors)
        assert guidance is not None
        assert "value the user supplied for this deployment or ask for it" in guidance["codes"]["plugin_options_invalid"]["suggested_fix"]
        assert any(
            error.error_code == "plugin_options_invalid" and "deployment value" in error.message
            for error in sample_candidate.result.validation.errors
        )

    def test_recommended_alias_less_controls_do_not_mutate_the_exemplar(self, tmp_path: Path) -> None:
        view, _snapshot = _direct_control_view(tmp_path, control_mode="recommend")
        args = fork_coalesce_exemplar_args(view)
        assert args is not None

        plugins = {node.get("plugin") for node in args["nodes"]}
        assert "azure_prompt_shield" not in plugins
        assert "azure_content_safety" not in plugins

    def test_topology_exemplar_renders_and_validates_without_a_usable_llm_profile(self, tmp_path: Path) -> None:
        """No usable llm profile -> the SAME topology with non-LLM branches.

        Fork/gate/coalesce WIRING is pure topology, independent of LLMs — only
        the branch contents need a profile. Gating the whole section on an llm
        profile alias (as the module originally did) meant a deployment with no
        visible LLM profile lost the topology teaching entirely, which is
        exactly backwards. Branch transforms are drawn deterministically from
        the policy-visible catalog: ``passthrough`` when available, otherwise
        the first alphabetic candidate whose only required option is
        ``schema``. The same plugin/configuration on both branches guarantees
        the union coalesce does not mix runtime schema modes.
        """
        view, _snapshot = _trained_view()
        args = fork_coalesce_exemplar_args(view)
        assert args is not None

        _assert_operator_ruled_topology(args)
        nodes = args["nodes"]
        assert all(node.get("plugin") != "llm" for node in nodes)
        rendered = json.dumps(args)
        # Nothing llm-flavored may leak into the profile-less variant: no
        # profile alias, no interpretation review rows (llm-node concern).
        assert '"profile"' not in rendered
        assert "interpretation_requirements" not in rendered
        # Deterministic branch pick, recomputed here from the same posture:
        # first two alphabetically that are non-LLM, non-batch-aware, and
        # authorable with only the universal schema option.
        from elspeth.plugins.infrastructure.manager import get_shared_plugin_manager

        batch_aware = {cls.name for cls in get_shared_plugin_manager().get_transforms() if cls.is_batch_aware}
        renderable = sorted(
            plugin.name
            for plugin in view.list_transforms()
            if plugin.name != "llm"
            and plugin.name not in batch_aware
            and {field.name for field in plugin.config_fields if field.required} <= {"schema"}
        )
        gate = next(node for node in nodes if node["node_type"] == "gate")
        branch_plugins = [node["plugin"] for node in nodes if node.get("input") in gate["fork_to"]]
        expected_plugin = "passthrough" if "passthrough" in renderable else renderable[0]
        assert branch_plugins == [expected_plugin, expected_plugin]
        # The exact bytes the prompt carries must build under this posture.
        (tmp_path / "outputs").mkdir(exist_ok=True)
        content = args["source"]["inline_blob"]["content"]
        context = _custody_context(tmp_path, content)
        candidate = build_set_pipeline_candidate(args, _empty_state(), context)
        rejection = None if candidate.acceptable else candidate.result.validation.errors[0].message
        assert candidate.acceptable is True, f"topology exemplar rejected: {rejection}"

    def test_trained_posture_payload_carries_the_topology_exemplar(self) -> None:
        """The aids payload renders fork_coalesce even with no llm profile."""
        view, _snapshot = _trained_view()

        payload = build_planner_authoring_aids(view)

        section = payload["fork_coalesce"]
        assert section["set_pipeline_exemplar"] == {"pipeline": fork_coalesce_exemplar_args(view)}


class TestSelectedControlProfile:
    """Selection contract for the exemplar's required-control wiring."""

    def test_required_with_aliases_returns_plugin_and_alias(self, tmp_path: Path) -> None:
        from elspeth.contracts.plugin_capabilities import PluginCapability
        from elspeth.web.composer.planner_authoring_aids import _selected_control_profile

        view, _snapshot = _guardrail_profile_view(tmp_path)

        assert _selected_control_profile(view, PluginCapability.PROMPT_SHIELD) == (
            "aws_bedrock_prompt_shield",
            "prompt-approved",
        )
        assert _selected_control_profile(view, PluginCapability.CONTENT_SAFETY) == (
            "aws_bedrock_content_safety",
            "content-approved",
        )

    def test_required_without_aliases_returns_plugin_with_no_alias(self, tmp_path: Path) -> None:
        from elspeth.contracts.plugin_capabilities import PluginCapability
        from elspeth.web.composer.planner_authoring_aids import _selected_control_profile

        view, snapshot = _direct_control_view(tmp_path)
        # Precondition, stated as the ABSENT-PAIR fact rather than a defaulted
        # read: build_plugin_snapshot records a usable_profile_aliases pair
        # only for a WebConfigAuthority.OPERATOR_PROFILED plugin, and these
        # Azure controls are USER_CONFIGURABLE_WITH_POLICY, so the pair is
        # missing entirely. _selected_control_profile must answer the
        # restrictive () to that absence, never credit the control with an
        # alias the snapshot did not grant it.
        aliases_by_plugin = dict(snapshot.usable_profile_aliases)
        for capability in (PluginCapability.PROMPT_SHIELD, PluginCapability.CONTENT_SAFETY):
            selected = dict(snapshot.selected)[capability]
            assert selected is not None
            assert selected not in aliases_by_plugin

        assert _selected_control_profile(view, PluginCapability.PROMPT_SHIELD) == ("azure_prompt_shield", None)
        assert _selected_control_profile(view, PluginCapability.CONTENT_SAFETY) == ("azure_content_safety", None)

    def test_recommend_mode_returns_none_even_with_a_selection(self, tmp_path: Path) -> None:
        from elspeth.contracts.plugin_capabilities import PluginCapability
        from elspeth.web.composer.planner_authoring_aids import _selected_control_profile

        for view, _snapshot in (
            _guardrail_profile_view(tmp_path, control_mode="recommend"),
            _direct_control_view(tmp_path, control_mode="recommend"),
        ):
            assert _selected_control_profile(view, PluginCapability.PROMPT_SHIELD) is None
            assert _selected_control_profile(view, PluginCapability.CONTENT_SAFETY) is None


class TestExemplarDomainDisjointness:
    """Exemplars teach STRUCTURE, never a live acceptance test's solution.

    The fork/coalesce exemplar previously mirrored the live colour-A/B
    acceptance test (color_name/hex source fields, tone/usage branches,
    emotional-tone prompts) — effectively the test's answer key. When a live
    test's domain vocabulary appears in an exemplar, the test measures
    pack-lookup, not planner capability, and its pass signal is contaminated.
    These tests pin the neutral domains and the structural elements that must
    survive any future domain change.
    """

    # The live colour A/B acceptance vocabulary. json.dumps + lowercase scan.
    _COLOUR_ACCEPTANCE_TOKENS = ("color_name", "hex", "cerulean", "saffron", "colour", "color")

    def test_fork_coalesce_exemplar_is_disjoint_from_the_colour_acceptance_domain(self, tmp_path: Path) -> None:
        trained_view, _ = _trained_view()
        profile_view, _ = _profile_view(tmp_path)
        for view in (trained_view, profile_view):
            args = fork_coalesce_exemplar_args(view)
            assert args is not None
            rendered = json.dumps(args).lower()
            for token in self._COLOUR_ACCEPTANCE_TOKENS:
                assert token not in rendered, f"acceptance-domain token {token!r} in fork/coalesce exemplar"
            # The neutral domain is present and carried end to end: source
            # schema fields reappear in the cleanup mapping.
            assert "ticket_id" in rendered and "body" in rendered

    def test_source_custody_exemplar_is_domain_neutral(self) -> None:
        view, _snapshot = _trained_view()
        args = source_custody_exemplar_args(view)
        assert args is not None
        rendered = json.dumps(args).lower()
        for token in self._COLOUR_ACCEPTANCE_TOKENS:
            assert token not in rendered, f"acceptance-domain token {token!r} in custody exemplar"
        # The old quarterly-totals domain is retired with the rewrite.
        assert "quarterly" not in rendered
        assert "sku" in rendered

    def test_llm_branch_prompts_interpolate_the_row_namespace_over_guaranteed_fields(self, tmp_path: Path) -> None:
        """Prompts use {{ row.<field> }} and only name source-guaranteed fields.

        Candidate-level CI does not validate prompt interpolation (the run-19
        readiness rejection came from planners copying a {{ field }} prompt),
        so the exemplar's prompts are pinned here: every placeholder uses the
        row namespace and resolves to a field the source guarantees.
        """
        import re

        view, _snapshot = _profile_view(tmp_path)
        args = fork_coalesce_exemplar_args(view)
        assert args is not None
        guaranteed = set(args["source"]["options"]["schema"]["guaranteed_fields"])
        llms = [node for node in args["nodes"] if node.get("plugin") == "llm"]
        assert len(llms) == 2
        for llm in llms:
            prompt = llm["options"]["prompt_template"]
            placeholders = re.findall(r"\{\{\s*([^}]+?)\s*\}\}", prompt)
            assert placeholders, "each branch prompt must interpolate the row"
            for placeholder in placeholders:
                assert placeholder.startswith("row."), f"placeholder {{{{ {placeholder} }}}} must use the row namespace"
                assert placeholder.removeprefix("row.") in guaranteed
            # Ownership doctrine (G3 + run-3 E6): backend-owned reviews are
            # never hand-authored. The sentiment branch authors no judgment
            # semantics and stages nothing; the urgency branch authors a
            # category rubric and stages exactly its own wired vague_term row.
            if llm["id"] == "assess_urgency":
                rows = llm["options"]["interpretation_requirements"]
                assert [row["kind"] for row in rows] == ["vague_term"]
            else:
                assert "interpretation_requirements" not in llm["options"]

    def test_payload_states_the_per_branch_shape_rule(self, tmp_path: Path) -> None:
        view, _snapshot = _profile_view(tmp_path)

        payload = build_planner_authoring_aids(view)

        section = payload["fork_coalesce"]
        assert section["set_pipeline_exemplar"] == {"pipeline": fork_coalesce_exemplar_args(view)}
        rules = " ".join(section["rules"])
        assert "SHAPE SELECTION" in rules  # run-3 E1: selection rule, not preference
        assert "SINGLE llm node with named queries" in rules
        assert "query_input_mode: ordered" in rules
        assert "fork/coalesce when branch settings, inputs or processing chains differ" in rules


class TestDiscoveryDigest:
    def test_digest_carries_bounded_prohibited_plugin_facts_without_inventory_call(self) -> None:
        view, _snapshot = _trained_view()
        prohibited = PluginSummary(
            name="named_but_prohibited",
            description="Categorically unavailable on the web surface.",
            plugin_type="source",
            config_fields=[],
        )
        view.list_prohibited_sources = lambda: [prohibited]  # type: ignore[method-assign]

        digest = discovery_digest(view)

        assert digest["prohibited"]["sources"] == [
            {
                "name": "named_but_prohibited",
                "reason": "plugin_not_allowed_on_web",
                "explanation": (
                    "the plugin is installed and authorized for this deployment's runtime but prohibited on the "
                    "web authoring surface by security policy"
                ),
            }
        ]
        assert len(planner_authoring_aids.canonical_json(digest).encode("utf-8")) <= 28 * 1024

    def test_digest_covers_every_policy_visible_plugin(self) -> None:
        """DISCOVERY_CYCLE churn re-derives the catalog; the digest IS the catalog."""
        view, _snapshot = _trained_view()

        digest = discovery_digest(view)

        assert {entry["name"] for entry in digest["sources"]} == {plugin.name for plugin in view.list_sources()}
        assert {entry["name"] for entry in digest["transforms"]} == {plugin.name for plugin in view.list_transforms()}
        assert {entry["name"] for entry in digest["sinks"]} == {plugin.name for plugin in view.list_sinks()}

    def test_digest_entries_carry_bounded_selection_facts_without_contract_hints(self) -> None:
        view, _snapshot = _trained_view()

        digest = discovery_digest(view)

        csv_source = next(entry for entry in digest["sources"] if entry["name"] == "csv")
        assert csv_source["purpose"] == next(plugin.description for plugin in view.list_sources() if plugin.name == "csv")
        assert {"schema", "path", "on_validation_failure"} <= set(csv_source["required_options"])
        json_sink = next(entry for entry in digest["sinks"] if entry["name"] == "json")
        assert "composer_hints" not in json_sink
        assert json_sink["purpose"]

    def test_every_declared_prohibition_and_tag_set_reaches_the_digest_verbatim(self) -> None:
        """The always-present tier states what a plugin must NOT be used for.

        g11 (elspeth-afdf55a17c): a planner authored multiline LLM text into
        the ``text`` sink, which diverts any value bearing CR or LF. The sink
        had said so all along in ``usage_when_not_to_use`` — but only in a
        ``list_sinks`` result the digest guidance tells the planner it rarely
        needs. A selection rule carried solely by a tool the planner is
        steered away from is a rule it will usually not read.
        """
        view, _snapshot = _trained_view()

        digest = discovery_digest(view)

        for kind, plugins in (("sources", view.list_sources()), ("transforms", view.list_transforms()), ("sinks", view.list_sinks())):
            entries = {entry["name"]: entry for entry in digest[kind]}
            for plugin in plugins:
                entry = entries[plugin.name]
                if plugin.usage_when_not_to_use is None:
                    assert "not_for" not in entry
                else:
                    # Verbatim, never summarized: a shortened prohibition
                    # reads as a narrower rule than the one declared.
                    assert entry["not_for"] == plugin.usage_when_not_to_use
                assert entry.get("capability_tags", []) == list(plugin.capability_tags)
                assert entry.get("aggregation_output_modes", []) == list(plugin.aggregation_output_modes)

    def test_digest_fits_the_canonical_utf8_selection_budget(self) -> None:
        from elspeth.core.canonical import canonical_json

        view, _snapshot = _trained_view()

        rendered = canonical_json(discovery_digest(view)).encode("utf-8")

        assert len(rendered) <= 28 * 1024

    def test_digest_bounds_synthetic_public_prose_without_losing_plugin_identities(self) -> None:
        from elspeth.core.canonical import canonical_json

        view, _snapshot = _trained_view()
        summaries: dict[str, list[PluginSummary]] = {"source": [], "transform": [], "sink": []}
        for kind in summaries:
            summaries[kind] = [
                PluginSummary(
                    name=f"synthetic_{kind}_{index:02d}",
                    description=f"purpose-{index}-" + ("p" * 12_000),
                    plugin_type=kind,
                    config_fields=[],
                    usage_when_not_to_use=f"prohibition-{index}-" + ("n" * 12_000),
                    capability_tags=("synthetic",),
                )
                for index in range(12)
            ]

        digest = discovery_digest(view, summaries=summaries)

        assert len(canonical_json(digest).encode("utf-8")) <= 28 * 1024
        assert digest["budget"]["max_canonical_bytes"] == 28 * 1024
        assert digest["budget"]["canonical_bytes_used"] <= digest["budget"]["max_canonical_bytes"]
        assert digest["budget"]["omitted_public_text_count"] > 0
        for kind, entries in (("source", digest["sources"]), ("transform", digest["transforms"]), ("sink", digest["sinks"])):
            assert [entry["name"] for entry in entries] == [plugin.name for plugin in summaries[kind]]
            for entry in entries:
                assert entry["required_options"] == []
                assert "purpose" not in entry
                assert entry["purpose_omitted"]["sha256"]
                assert entry["purpose_omitted"]["details_via"] == f"list_{kind}s"
                assert "not_for" not in entry
                assert entry["not_for_omitted"]["sha256"]
                # The list_transforms selection index carries no prohibition; that
                # plugin's get_plugin_schema result does.
                assert entry["not_for_omitted"]["details_via"] == ("get_plugin_schema" if kind == "transform" else f"list_{kind}s")

    def test_over_cap_fallback_keeps_every_transform_prohibition_inline(self) -> None:
        """The all-prose fallback never turns the catalog into per-transform schema reads.

        Every text is under the 1 KiB per-text limit, so only the over-cap
        fallback omits anything: transform purposes go (one list_transforms
        call returns them), transform prohibitions stay inline.
        """
        from elspeth.core.canonical import canonical_json
        from elspeth.web.composer import planner_authoring_aids as aids_module

        view, _snapshot = _trained_view()
        summaries: dict[str, list[PluginSummary]] = {
            "source": [PluginSummary(name="synthetic_source", description="Reads rows.", plugin_type="source", config_fields=[])],
            "transform": [
                PluginSummary(
                    name=f"synthetic_transform_{index:02d}",
                    description=f"purpose-{index}-" + ("p" * 900),
                    plugin_type="transform",
                    config_fields=[],
                    usage_when_not_to_use=f"prohibition-{index}-" + ("n" * 300),
                    capability_tags=("synthetic",),
                )
                for index in range(30)
            ],
            "sink": [PluginSummary(name="synthetic_sink", description="Writes rows.", plugin_type="sink", config_fields=[])],
        }
        inline = {
            "sources": [],
            "transforms": [
                {"name": item.name, "purpose": item.description, "not_for": item.usage_when_not_to_use} for item in summaries["transform"]
            ],
            "sinks": [],
        }
        assert len(canonical_json(inline).encode("utf-8")) > 28 * 1024

        digest = discovery_digest(view, summaries=summaries)

        assert digest["budget"]["canonical_bytes_used"] <= digest["budget"]["max_canonical_bytes"] == 28 * 1024
        # The 30 long transform purposes only. The short source and sink
        # purposes stay inline: their stubs would be larger than the text.
        assert digest["budget"]["omitted_public_text_count"] == 30
        for kind in ("sources", "sinks"):
            [short] = digest[kind]
            assert "purpose_omitted" not in short
            assert "purpose" in short
            assert short["purpose"] in {"Reads rows.", "Writes rows."}
        for entry, summary in zip(digest["transforms"], summaries["transform"], strict=True):
            assert "not_for_omitted" not in entry
            assert "not_for" in entry
            assert entry["not_for"] == summary.usage_when_not_to_use
            assert "purpose" not in entry
            assert entry["purpose_omitted"]["details_via"] == "list_transforms"
        aids = {"discovery_digest": {"plugins": digest}}
        assert discovery_digest_detail_tools(aids) == ("list_transforms",)
        assert "discovery_digest_schema_reads" in aids_module.__all__
        assert aids_module.discovery_digest_schema_reads(aids) == ()

    def test_over_cap_fallback_on_the_live_catalog_shrinks_without_schema_gaps(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Forced just under the live size, the fallback must shrink the digest and keep prohibitions inline."""
        from elspeth.web.composer import planner_authoring_aids as aids_module

        view, _snapshot = _trained_view()
        live = discovery_digest(view)
        live_bytes = live["budget"]["canonical_bytes_used"]
        assert live["budget"]["omitted_public_text_count"] == 0
        monkeypatch.setattr(aids_module, "_DISCOVERY_DIGEST_MAX_CANONICAL_BYTES", live_bytes - 1)

        digest = discovery_digest(view)

        assert digest["budget"]["canonical_bytes_used"] < live_bytes
        assert digest["budget"]["canonical_bytes_used"] <= digest["budget"]["max_canonical_bytes"] == live_bytes - 1
        assert digest["budget"]["omitted_public_text_count"] > 0
        for entry in digest["transforms"]:
            assert "not_for_omitted" not in entry
        aids = {"discovery_digest": {"plugins": digest}}
        assert "discovery_digest_schema_reads" in aids_module.__all__
        assert aids_module.discovery_digest_schema_reads(aids) == ()

    def test_digest_omission_hash_is_literal_utf8_sha256(self) -> None:
        view, _snapshot = _trained_view()
        purpose = "literal-purpose-" + ("p" * 2_000)
        summaries = {
            "source": [PluginSummary(name="hashed", description=purpose, plugin_type="source", config_fields=[])],
            "transform": [],
            "sink": [],
        }

        entry = discovery_digest(view, summaries=summaries)["sources"][0]

        assert entry["purpose_omitted"]["sha256"] == hashlib.sha256(purpose.encode("utf-8")).hexdigest()

    def test_digest_budgeting_uses_bounded_envelope_serializations(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        view, _snapshot = _trained_view()
        summaries = {
            "source": [
                PluginSummary(
                    name=f"bounded_{index:02d}",
                    description=f"purpose-{index}-" + ("p" * 700),
                    plugin_type="source",
                    config_fields=[],
                    usage_when_not_to_use=f"prohibition-{index}-" + ("n" * 700),
                )
                for index in range(40)
            ],
            "transform": [],
            "sink": [],
        }
        original = planner_authoring_aids.canonical_json
        calls = 0

        def counted(value: object) -> str:
            nonlocal calls
            calls += 1
            return original(value)

        monkeypatch.setattr(planner_authoring_aids, "canonical_json", counted)

        digest = discovery_digest(view, summaries=summaries)

        assert len(original(digest).encode("utf-8")) <= 28 * 1024
        assert calls <= 8

    def test_digest_fails_closed_when_identity_facts_alone_exceed_budget(self) -> None:
        view, _snapshot = _trained_view()
        summaries = {
            "source": [
                PluginSummary(
                    name=f"identity_{index:04d}_" + ("x" * 96),
                    description="",
                    plugin_type="source",
                    config_fields=[],
                )
                for index in range(400)
            ],
            "transform": [],
            "sink": [],
        }

        with pytest.raises(RuntimeError, match="discovery_digest_budget_invariant"):
            discovery_digest(view, summaries=summaries)

    @pytest.mark.parametrize("name", ["web_scrape", "llm", "field_mapper"])
    @pytest.mark.asyncio
    async def test_selected_plugin_schema_remains_available_when_compact_attachment_budget_is_spent(
        self, name: str, tmp_path: Path, tool_context: ToolContext, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The repair ledger can only hold an empty list; discovery still answers in compact form."""
        from elspeth.web.composer import pipeline_planner
        from tests.unit.web.composer.test_pipeline_planner import (
            _plan,
            _response,
            _schema_read_results,
            _ScriptedCompletion,
            _text_response,
        )

        arguments = {"plugin_type": "transform", "name": name}
        monkeypatch.setattr(pipeline_planner, "_SELECTED_SCHEMA_CONTRACTS_BUDGET_BYTES", 2)
        completion = _ScriptedCompletion(
            _response(("get_plugin_schema", arguments)),
            _text_response("Schema inspected."),
        )
        with pytest.raises(pipeline_planner.PlannerDeclined):
            await _plan(tmp_path=tmp_path, tool_context=tool_context, completion=completion)
        (result,) = _schema_read_results(completion.requests[1])
        assert result["success"] is True
        assert result["data"].get("plugin_id") == f"transform/{name}"
        assert "schema_hash" in result["data"]

    def test_text_sink_digest_entry_states_the_multiline_prohibition(self) -> None:
        """The exact g11 regression anchor, held on the stable token only.

        Phase 1 of the fix plan extends this sentence with a ``line_explode``
        remedy, so pinning the whole string would pin prose that is expected
        to change. What must not regress is that the digest — not only a
        ``list_sinks`` result — tells the planner the sink refuses multiline.
        """
        view, _snapshot = _trained_view()

        text_sink = next(entry for entry in discovery_digest(view)["sinks"] if entry["name"] == "text")

        assert "multiline" in text_sink["not_for"]

    def test_digest_carries_no_worked_example_and_says_so(self) -> None:
        """``example_use`` is YAML and unvalidated; the omission is disclosed.

        Every worked shape this module renders is run through the real
        candidate builder by these tests, so a drifting exemplar fails CI.
        ``example_use`` has no such gate and is written in YAML, while this
        surface authors through ``set_pipeline``. Carrying it in the
        always-present tier would teach an unverified shape in the wrong
        language — so it is omitted, and the guidance states the omission
        instead of leaving the planner to infer the digest is complete.
        """
        view, _snapshot = _trained_view()

        digest = discovery_digest(view)

        assert all("example_use" not in entry for kind in ("sources", "transforms", "sinks") for entry in digest[kind])
        assert "carry no worked example" in planner_authoring_aids._DISCOVERY_DIGEST_GUIDANCE

    def test_prohibition_is_absent_rather_than_null_when_a_plugin_declares_none(self) -> None:
        """A third-party plugin may omit reference content; nulls are not carried."""
        summary = PluginSummary(
            name="third_party",
            description="External plugin with no reference content.",
            plugin_type="sink",
            config_fields=[],
        )

        entry = planner_authoring_aids._digest_entries([summary])[0]

        assert "not_for" not in entry
        assert "capability_tags" not in entry
        assert entry["name"] == "third_party"

    def test_capability_core_discovery_order_speaks_with_the_digest_voice(self) -> None:
        """The static core and the live digest guidance must agree, zero daylight.

        The campaign's central finding: in-context-every-turn contradictions
        dominate planner behavior. The core's discovery-order steps and the
        digest's short-circuit guidance ride in the same context every turn,
        so where they overlap they must share exact sentences — a core that
        says "read the inventories with list_*" every turn undercuts the
        digest on the DISCOVERY_CYCLE failure mode it exists to fix.
        """
        from elspeth.web.composer.capability_skill import load_pipeline_capability_core
        from elspeth.web.composer.planner_authoring_aids import _DISCOVERY_DIGEST_GUIDANCE

        # Word-for-word agreement is about words: collapse the markdown's
        # hard line wrapping before comparing.
        core = load_pipeline_capability_core()
        core_flat = " ".join(core.split())

        # The old unconditional re-discovery instruction must be gone.
        assert "Read the policy-visible inventories" not in core_flat
        assert "Read every selected plugin's authoritative options" not in core_flat
        # Digest-first scoping, shared word-for-word between both texts.
        shared_phrases = (
            "rendered from the live policy-visible catalog at prompt build and is current for this deployment",
            "plan directly from it",
            "for structured repair when a proposal is rejected",
        )
        for phrase in shared_phrases:
            assert phrase in core_flat, f"core lacks shared phrase: {phrase!r}"
            assert phrase in _DISCOVERY_DIGEST_GUIDANCE, f"digest guidance lacks shared phrase: {phrase!r}"
        # The narrowing must not disturb the closed provenance rules the core
        # keeps: model ids from the request-supplied catalog or list_models
        # and nothing else, secret discovery intact. The provenance set is
        # closed either way — a supplied catalog is the same policy-projected
        # fact list_models returns, so pre-supplying it removes a discovery
        # turn without widening where an identifier may come from.
        assert "Web LLMs require an offered `options.profile`" in core_flat
        assert "For local MCP model IDs use the supplied catalog or `list_models`" in core_flat
        assert "list_secret_refs" in core

    def test_payload_carries_digest_with_discovery_short_circuit_guidance(self) -> None:
        view, _snapshot = _trained_view()

        payload = build_planner_authoring_aids(view)

        section = payload["discovery_digest"]
        assert section["plugins"] == discovery_digest(view)
        guidance = section["guidance"]
        assert "rarely need" in guidance
        assert "get_plugin_schema" in guidance
        assert "current" in guidance
        assert "omitted_public_text_count" in guidance
        assert "details_via" in guidance
        # The digest short-circuits catalog re-discovery only: model ids still
        # come from a served catalog and nothing else, and structured-repair
        # tooling (get_plugin_assistance) keeps its role.
        assert "list_models" in guidance
        assert "get_plugin_assistance" in guidance


def _llmless_view() -> tuple[PolicyCatalogView, PluginAvailabilitySnapshot, Any]:
    """Trained catalog with both llm surfaces closed by policy.

    Returns the profile registry too: this helper can only prove the registry
    was untouched by its OWN probe, and the build under test runs later. Each
    consuming test re-asserts ``mock_calls == []`` AFTER
    ``build_planner_authoring_aids``, which is where a registry touch would
    actually put a mock repr into a digest entry.
    """
    from unittest.mock import MagicMock

    from elspeth.web.plugin_policy.models import PluginId
    from elspeth.web.plugin_policy.profiles import OperatorProfileRegistry

    catalog = create_catalog_service()
    trained = PluginAvailabilitySnapshot.for_trained_operator(catalog)
    snapshot = PluginAvailabilitySnapshot.create(
        policy_hash="model-catalog-llmless",
        principal_scope="local:model-catalog",
        available=frozenset(plugin_id for plugin_id in trained.available if plugin_id.name != "llm"),
        unavailable=(),
        selected=(),
        usable_profile_aliases=(),
        selected_profile_aliases=(),
        binding_generation_fingerprint="model-catalog-llmless-generation",
    )
    assert PluginId("transform", "llm") not in snapshot.available
    profiles = MagicMock(spec=OperatorProfileRegistry)
    view = PolicyCatalogView(catalog, snapshot, profiles)
    # No plugin has a usable alias here, so the projection must short-circuit
    # before the registry: a MagicMock summary reaching the digest would render
    # a mock repr as a plugin purpose and still leave the grammar assertions
    # green. Prove the view is real, not merely non-crashing.
    assert [plugin.name for plugin in view.list_transforms()] == [
        plugin.name for plugin in catalog.list_transforms() if PluginId("transform", plugin.name) in snapshot.available
    ]
    assert profiles.mock_calls == []
    return view, snapshot, profiles


class TestModelCatalogAid:
    """The compatibility catalog matches discovery but stays outside cached aids."""

    def test_provider_summary_matches_the_models_listing_unfiltered_mode(self) -> None:
        view, snapshot = _trained_view()

        catalog = planner_model_catalog()
        result = _dispatch_tool("list_models", {}, _empty_state(), view, plugin_snapshot=snapshot)

        assert result.success is True, result.to_dict()
        assert catalog["provider_model_counts"] == result.data["providers"]
        assert catalog["total_models"] == result.data["total_models"]

    def test_every_carried_list_matches_the_models_listing_filtered_mode(self) -> None:
        """The identifiers are the tool's own, in the tool's own form.

        A trailing-slash provider argument is an exact segment match in the
        tool, which is the grouping the unfiltered mode reports counts for —
        so each carried list must equal the tool's answer for its provider,
        OpenRouter's live-catalog substitution included.
        """
        view, snapshot = _trained_view()

        catalog = planner_model_catalog()

        assert catalog["models_by_provider"]
        for provider, identifiers in catalog["models_by_provider"].items():
            result = _dispatch_tool(
                "list_models",
                {"provider": f"{provider}/", "limit": 10_000},
                _empty_state(),
                view,
                plugin_snapshot=snapshot,
            )
            assert result.success is True, result.to_dict()
            assert result.data["truncated"] is False
            # The tool result is deep-frozen on the way out; only the sequence
            # type differs from the aid's mutable list.
            assert identifiers == list(result.data["models"]), provider
            assert len(identifiers) == catalog["provider_model_counts"][provider]

    def test_carried_providers_are_the_live_llm_provider_vocabulary(self) -> None:
        """The carried set is derived from the two live ``provider`` literals.

        The subset direction alone is not enough. It permits an authorable
        provider with a non-zero count to be missing from BOTH
        ``models_by_provider`` and ``models_omitted`` while
        ``authorable_providers`` still names it — identifiers that vanish with
        no disclosure and no marker to follow, which is exactly the silent
        under-supply the aid exists to prevent. The positive direction is
        pinned below: every authorable provider the catalog knows models for is
        either carried or explicitly deferred.
        """
        from elspeth.plugins.sources.llm.config import LLMSourceConfig
        from elspeth.plugins.transforms.llm.base import LLMConfig

        catalog = planner_model_catalog()

        declared = {*get_args(LLMConfig.model_fields["provider"].annotation)} | {
            *get_args(LLMSourceConfig.model_fields["provider"].annotation)
        }
        assert catalog["authorable_providers"] == sorted(declared)
        assert set(catalog["models_by_provider"]) <= declared
        for provider in catalog["authorable_providers"]:
            if provider in catalog["provider_model_counts"] and catalog["provider_model_counts"][provider]:
                assert provider in catalog["models_by_provider"] or any(
                    omission["provider"] == provider for omission in catalog["models_omitted"]
                ), provider

    def test_identifiers_are_not_carried_for_providers_an_llm_node_cannot_name(self) -> None:
        """Counts stay complete; only the unspendable identifier lists drop out."""
        catalog = planner_model_catalog()

        unauthorable = set(catalog["provider_model_counts"]) - set(catalog["authorable_providers"])
        assert unauthorable, "the litellm catalog should know providers an llm node cannot name"
        assert not unauthorable & set(catalog["models_by_provider"])
        assert all(catalog["provider_model_counts"][provider] > 0 for provider in unauthorable)

    def test_an_authorable_provider_the_catalog_knows_nothing_about_carries_no_key(self) -> None:
        """An empty list would claim the deployment serves no model for it."""
        catalog = planner_model_catalog()

        for provider in catalog["authorable_providers"]:
            if provider not in catalog["provider_model_counts"]:
                assert provider not in catalog["models_by_provider"]
        assert all(identifiers for identifiers in catalog["models_by_provider"].values())

    def test_catalog_fits_its_canonical_utf8_budget(self) -> None:
        from elspeth.core.canonical import canonical_json

        catalog = planner_model_catalog()

        rendered = canonical_json(catalog).encode("utf-8")
        assert len(rendered) <= 8 * 1024
        assert catalog["budget"]["canonical_bytes_used"] == len(rendered)
        assert catalog["budget"]["max_canonical_bytes"] == 8 * 1024
        assert catalog["budget"]["omitted_provider_count"] == len(catalog["models_omitted"])

    def test_catalog_growth_defers_large_provider_without_dropping_small_provider(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from elspeth.core.canonical import canonical_json

        bedrock = ["bedrock/test-model-a", "bedrock/test-model-b"]
        openrouter = frozenset(f"openrouter/provider/model-{index:04d}-with-a-long-deployment-name" for index in range(300))
        monkeypatch.setattr(planner_authoring_aids, "read_litellm_model_list", lambda: tuple(bedrock))
        monkeypatch.setattr(planner_authoring_aids, "get_catalog_values", lambda _catalog: openrouter)

        catalog = planner_model_catalog()

        assert catalog["models_by_provider"] == {"bedrock": bedrock}
        assert catalog["provider_model_counts"] == {"bedrock": 2, "openrouter": 300}
        assert catalog["total_models"] == 302
        assert catalog["models_omitted"] == [{"provider": "openrouter", "model_count": 300, "details_via": "list_models"}]
        assert len(canonical_json(catalog).encode("utf-8")) <= 8 * 1024
        assert planner_model_catalog() == catalog

    def test_over_budget_defers_whole_lists_and_keeps_the_counts(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Whole lists or none: a sliced list reads as a complete one."""
        from elspeth.core.canonical import canonical_json

        monkeypatch.setattr(planner_authoring_aids, "_MODEL_CATALOG_MAX_CANONICAL_BYTES", 128 * 1024)
        full = planner_model_catalog()
        monkeypatch.setattr(planner_authoring_aids, "_MODEL_CATALOG_MAX_CANONICAL_BYTES", 4 * 1024)

        catalog = planner_model_catalog()

        assert catalog["provider_model_counts"] == full["provider_model_counts"]
        assert catalog["total_models"] == full["total_models"]
        for provider, identifiers in catalog["models_by_provider"].items():
            assert identifiers == full["models_by_provider"][provider]
        assert catalog["models_omitted"] == [
            {"provider": provider, "model_count": len(identifiers), "details_via": "list_models"}
            for provider, identifiers in sorted(full["models_by_provider"].items())
            if provider not in catalog["models_by_provider"]
        ]
        assert catalog["models_omitted"]
        assert catalog["budget"]["omitted_provider_count"] + len(catalog["models_by_provider"]) == len(full["models_by_provider"])
        assert len(canonical_json(catalog).encode("utf-8")) <= 4 * 1024

    def test_catalog_fails_closed_when_the_counts_alone_exceed_budget(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The raise is the SECOND gate, reached only after deferral still failed."""
        settled: list[dict[str, Any]] = []
        measure = planner_authoring_aids._model_catalog_size

        def spy(catalog: Any) -> int:
            settled.append(json.loads(json.dumps(catalog)))
            return measure(catalog)

        monkeypatch.setattr(planner_authoring_aids, "_model_catalog_size", spy)
        monkeypatch.setattr(planner_authoring_aids, "_MODEL_CATALOG_MAX_CANONICAL_BYTES", 64)

        with pytest.raises(RuntimeError, match=r"model_catalog_budget_invariant"):
            planner_model_catalog()

        # A no-op deferral arm would raise here too, and this is what tells the
        # two apart: the lists were dropped and disclosed before the raise.
        assert settled[-1]["models_by_provider"] == {}
        assert settled[-1]["models_omitted"]
        assert settled[0]["models_by_provider"]

    def test_payload_defers_literal_model_catalogs_on_every_surface(self) -> None:
        view, _snapshot = _trained_view()
        llmless, _llmless_snapshot, profiles = _llmless_view()

        assert "model_catalog" not in build_planner_authoring_aids(view)
        assert "model_catalog" not in build_planner_authoring_aids(llmless)
        # After the build, not only after the helper's own probe: a registry
        # touch during the sweep is what would put a mock repr in a digest.
        assert profiles.mock_calls == []

    def test_guidance_requires_fresh_model_discovery_for_literal_identifiers(self) -> None:
        view, _snapshot = _trained_view()

        guidance = build_planner_authoring_aids(view)["discovery_digest"]["guidance"]
        assert "Web LLMs require options.profile." in guidance
        assert "On local MCP, literal model identifiers come only from a fresh list_models result, never from training" in guidance
        assert "Usable operator-profile aliases are already listed for each plugin" in guidance
        assert "profile-bound authoring needs no model-catalog lookup" in guidance

    def test_a_profile_bound_slug_is_absent_from_aids_while_public_catalog_remains_discoverable(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Private profile bindings do not enter aids even when publicly listed."""
        public_models = frozenset({"anthropic/claude-sonnet-4.6", "openai/gpt-4o"})
        monkeypatch.setattr(planner_authoring_aids, "get_catalog_values", lambda _catalog: public_models)
        view, _snapshot = _source_only_profile_view(tmp_path)

        aids = build_planner_authoring_aids(view)
        assert "model_catalog" not in aids
        assert planner_model_catalog()["models_by_provider"]["openrouter"] == sorted(public_models)
        assert "anthropic/claude-sonnet-4.6" not in json.dumps(aids)
        assert "OPENROUTER_API_KEY" not in json.dumps(aids)

    def test_memo_keys_on_policy_snapshot_while_models_are_discovered_separately(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Catalog priming cannot change aids; a policy snapshot change must."""
        builds: list[str] = []
        identity = ["bundled-sha", "bundled"]

        def build(_catalog: object) -> dict[str, str]:
            builds.append(identity[0])
            return {"purpose": identity[0]}

        monkeypatch.setattr(planner_authoring_aids, "_build_planner_authoring_aids", build)
        catalog: Any = SimpleNamespace(snapshot=SimpleNamespace(snapshot_hash="one-policy-snapshot"))

        first = planner_authoring_aids.build_planner_authoring_aids(catalog)
        repeat = planner_authoring_aids.build_planner_authoring_aids(catalog)
        identity[0], identity[1] = "live-sha", "live"
        after_prime = planner_authoring_aids.build_planner_authoring_aids(catalog)
        changed_policy: Any = SimpleNamespace(snapshot=SimpleNamespace(snapshot_hash="another-policy-snapshot"))
        after_policy_change = planner_authoring_aids.build_planner_authoring_aids(changed_policy)

        assert first == repeat == {"purpose": "bundled-sha"}
        assert after_prime == first
        assert after_policy_change == {"purpose": "live-sha"}
        assert builds == ["bundled-sha", "live-sha"]
        assert sorted(planner_authoring_aids._AIDS_MEMO) == [
            "another-policy-snapshot",
            "one-policy-snapshot",
        ]


class TestExpressionGrammarAid:
    """F5: a deployment-static public reference cost one turn per gate shape."""

    def test_grammar_is_the_tools_own_reference_verbatim(self) -> None:
        from elspeth.web.composer.tools.generation import get_expression_grammar

        view, _snapshot = _trained_view()

        section = build_planner_authoring_aids(view)["expression_grammar"]

        assert section["grammar"] == get_expression_grammar()
        assert "grammar_omitted" not in section

    def test_grammar_is_carried_on_every_deployment(self) -> None:
        """Gate conditions are structural, so no plugin visibility gates it."""
        llmless, _snapshot, profiles = _llmless_view()

        assert build_planner_authoring_aids(llmless)["expression_grammar"] == planner_expression_grammar()
        # After the build: a registry touch during the sweep would put a mock
        # repr into a digest entry and leave this assertion the only witness.
        assert profiles.mock_calls == []

    def test_grammar_fits_its_canonical_utf8_budget(self) -> None:
        from elspeth.core.canonical import canonical_json

        section = planner_expression_grammar()

        rendered = canonical_json(section).encode("utf-8")
        assert len(rendered) <= 8 * 1024
        assert section["budget"]["canonical_bytes_used"] == len(rendered)
        assert section["budget"]["max_canonical_bytes"] == 8 * 1024

    def test_over_budget_defers_the_whole_reference_with_its_hash(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from elspeth.core.canonical import canonical_json
        from elspeth.web.composer.tools.generation import get_expression_grammar

        monkeypatch.setattr(planner_authoring_aids, "_EXPRESSION_GRAMMAR_MAX_CANONICAL_BYTES", 2 * 1024)

        section = planner_expression_grammar()

        assert "grammar" not in section
        assert section["grammar_omitted"] == {
            "sha256": hashlib.sha256(get_expression_grammar().encode("utf-8")).hexdigest(),
            "details_via": "get_expression_grammar",
        }
        assert len(canonical_json(section).encode("utf-8")) <= 2 * 1024

    def test_grammar_fails_closed_when_the_marker_alone_exceeds_budget(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(planner_authoring_aids, "_EXPRESSION_GRAMMAR_MAX_CANONICAL_BYTES", 32)

        with pytest.raises(RuntimeError, match=r"expression_grammar_budget_invariant"):
            planner_expression_grammar()

    def test_guidance_names_the_static_reference_and_its_deferral_marker(self) -> None:
        view, _snapshot = _trained_view()

        guidance = build_planner_authoring_aids(view)["expression_grammar"]["guidance"]

        assert "no discovery call" in guidance
        assert "grammar_omitted" in guidance
        assert "details_via" in guidance


class TestAuthoringAidsPayload:
    def test_set_pipeline_exemplars_match_the_web_provider_argument_envelope(self) -> None:
        """Prompt examples wrap flat canonical documents exactly as the web tool does."""
        from elspeth.contracts.composer_llm_audit import ToolContractDialect
        from elspeth.web.composer.provider_gateway import composer_loop_tool_definitions

        view, _snapshot = _trained_view()
        payload = build_planner_authoring_aids(view)
        semantic_exemplars = (
            source_custody_exemplar_args(view),
            fork_coalesce_exemplar_args(view),
            planner_authoring_aids.fork_row_union_exemplar_args(view),
            planner_authoring_aids.gate_routing_exemplar_args(view),
        )
        prompt_exemplars = (
            payload["source_custody"]["set_pipeline_exemplar_inline_blob"],
            payload["fork_coalesce"]["set_pipeline_exemplar"],
            payload["fork_row_union"]["set_pipeline_exemplar"],
            payload["gate_routing"]["set_pipeline_exemplar"],
        )
        provider_tool = next(
            tool for tool in composer_loop_tool_definitions(ToolContractDialect.NONE) if tool["function"]["name"] == "set_pipeline"
        )
        provider_schema = provider_tool["function"]["parameters"]
        validator = Draft202012Validator(provider_schema)

        assert all(exemplar is not None and "pipeline" not in exemplar for exemplar in semantic_exemplars)
        assert len(prompt_exemplars) == len(semantic_exemplars) == 4
        for prompt_args, semantic in zip(prompt_exemplars, semantic_exemplars, strict=True):
            assert prompt_args == {"pipeline": semantic}
            validator.validate(prompt_args)

    def test_payload_carries_the_custody_exemplar_and_the_closed_provenance_rule(self) -> None:
        view, _snapshot = _trained_view()

        payload = build_planner_authoring_aids(view)

        custody = payload["source_custody"]
        assert custody["set_pipeline_exemplar_inline_blob"] == {"pipeline": source_custody_exemplar_args(view)}
        blob_variant = source_custody_exemplar_args(view, blob_id=PLACEHOLDER_BLOB_ID)
        assert blob_variant is not None
        assert custody["existing_blob_source_binding"] == blob_variant["source"]
        rules = " ".join(custody["rules"])
        assert "ONLY from blob-tool output" in rules
        assert "inline_blob" in rules
        assert "Never fabricate" in rules

    def test_payload_never_carries_a_fabricated_blob_identifier(self) -> None:
        """The prompt teaches provenance; it must not model a fake UUID itself."""
        view, _snapshot = _trained_view()

        rendered = json.dumps(build_planner_authoring_aids(view))

        assert PLACEHOLDER_BLOB_ID in rendered
        assert "-4000-" not in rendered  # no synthetic UUID4-shaped identifiers
        assert rendered.count("blob_id") >= 1

    def test_payload_is_canonical_json_compatible(self) -> None:
        from elspeth.core.canonical import canonical_json

        view, _snapshot = _trained_view()

        canonical_json(build_planner_authoring_aids(view))


class TestPromptShieldRules:
    """A selected shield is attached by the model. A human decides whether to proceed without coverage."""

    def test_selected_recommended_shield_stays_an_advisory(self) -> None:
        from elspeth.contracts.plugin_capabilities import PluginCapability
        from elspeth.web.interpretation_state import PROMPT_SHIELD_USER_TERM

        view, snapshot = _trained_view()
        selected = dict(snapshot.selected).get(PluginCapability.PROMPT_SHIELD)
        assert selected is not None

        rendered = "\n".join(build_planner_authoring_aids(view)["prompt_shield"]["rules"])
        assert selected.name in rendered
        assert PROMPT_SHIELD_USER_TERM in rendered
        assert f"Put {selected.name} directly before each llm" in rendered
        assert "Respect explicit refusal or removal" in rendered
        assert "required, not advisory" not in rendered

    def test_shieldless_view_requires_a_specific_risk_draft(self) -> None:
        from unittest.mock import MagicMock

        from elspeth.contracts.plugin_capabilities import PluginCapability
        from elspeth.web.interpretation_state import (
            PROMPT_SHIELD_USER_TERM,
            PROMPT_SHIELD_WARNING_DRAFT,
        )
        from elspeth.web.plugin_policy.profiles import OperatorProfileRegistry

        catalog = create_catalog_service()
        trained = PluginAvailabilitySnapshot.for_trained_operator(catalog)
        shieldless = PluginAvailabilitySnapshot.create(
            policy_hash="prompt-shield-rules-shieldless",
            principal_scope="local:prompt-shield-rules",
            available=trained.available,
            unavailable=(),
            selected=tuple(
                (capability, plugin)
                for capability, plugin in dict(trained.selected).items()
                if capability is not PluginCapability.PROMPT_SHIELD
            ),
            usable_profile_aliases=(),
            selected_profile_aliases=(),
            binding_generation_fingerprint="prompt-shield-rules-generation",
        )
        view = PolicyCatalogView(catalog, shieldless, MagicMock(spec=OperatorProfileRegistry))

        aids = build_planner_authoring_aids(view)
        rules = aids["prompt_shield"]["rules"]
        rendered = "\n".join(rules)
        assert PROMPT_SHIELD_USER_TERM in rendered
        assert PROMPT_SHIELD_WARNING_DRAFT not in rendered
        assert "No prompt shield is selected" in rendered
        assert "steer the model" in rendered and "A person must acknowledge" in rendered
        assert "consider the available shield" not in rendered

    def test_rules_name_the_untrusted_producer_and_the_llm_attachment_point(self) -> None:
        """Both regimes name the untrusted producer and the llm attachment point.

        The shielded regime attaches a wired transform between them; the
        shieldless regime attaches the review row to the llm node's
        ``interpretation_requirements``.
        """
        view, _snapshot = _trained_view()

        rendered = "\n".join(build_planner_authoring_aids(view)["prompt_shield"]["rules"])
        assert "web_scrape" in rendered
        assert "llm" in rendered
        # Shielded deployment: the attachment point is the wiring, not a card.
        # Producer-neutral wording applies equally to fetched, generated,
        # retrieved, and document-extracted untrusted content.
        assert "directly before each llm you add or feed, without asking" in rendered

        from elspeth.web.composer.planner_authoring_aids import _prompt_shield_rules

        shieldless = "\n".join(_prompt_shield_rules(shield_plugin=None, untrusted_producers=("web_scrape",)))
        assert "web_scrape" in shieldless
        assert "llm" in shieldless
        assert "interpretation_requirements" in shieldless

    def test_rules_teach_every_untrusted_producer_in_the_contract_set(self) -> None:
        """The taught producers come from the contract set, so a new one is taught automatically.

        The aids intersect the contract's untrusted-producer set with the
        policy-visible transforms, so membership is the only thing that decides
        whether a producer is taught. Document extraction is in that set:
        Textract returns whatever text the uploaded document carried.
        """
        from elspeth.plugins.infrastructure.manager import untrusted_content_transform_names
        from elspeth.web.composer.planner_authoring_aids import _prompt_shield_rules

        untrusted_producer_names = untrusted_content_transform_names()
        assert "aws_textract_document_analysis" in untrusted_producer_names

        rendered = "\n".join(
            _prompt_shield_rules(
                shield_plugin="aws_bedrock_prompt_shield",
                untrusted_producers=tuple(sorted(untrusted_producer_names)),
            )
        )
        for producer in untrusted_producer_names:
            assert producer in rendered

    def test_non_fetch_producer_rules_make_no_fetch_or_remote_provenance_claim(self) -> None:
        """RAG content is untrusted without being an HTTP-fetch transform."""
        from elspeth.web.composer.planner_authoring_aids import _prompt_shield_rules

        rendered = "\n".join(_prompt_shield_rules(shield_plugin=None, untrusted_producers=("rag_retrieval",)))

        assert "untrusted or externally controlled upstream content" in rendered
        assert all(term not in rendered.casefold() for term in ("fetch", "internet", "remote"))

    def test_textract_is_shielded_but_never_taught_web_scrape_cleanup(self) -> None:
        """Document text is untrusted input, not raw HTML with a fingerprint field."""
        view, _snapshot = _trained_view()

        aids = build_planner_authoring_aids(view)
        shield_rules = "\n".join(aids["prompt_shield"]["rules"])
        cleanup_rules = "\n".join(aids["raw_html_cleanup"]["rules"])

        assert "aws_textract_document_analysis" in shield_rules
        assert "web_scrape" in cleanup_rules
        assert "aws_textract_document_analysis" not in cleanup_rules

    def test_recommend_mode_draft_names_the_selected_shield_not_azure(self) -> None:
        """Planner guidance must name only the selected shield."""
        from elspeth.web.composer.planner_authoring_aids import _prompt_shield_rules

        rendered = "\n".join(_prompt_shield_rules(shield_plugin="aws_bedrock_prompt_shield", untrusted_producers=("web_scrape",)))
        assert "azure_prompt_shield" not in rendered
        assert "aws_bedrock_prompt_shield" in rendered

    def test_section_renders_under_the_live_profile_posture(self, tmp_path: Path) -> None:
        # Pin that the section reaches the operator-profile posture (web_scrape
        # and llm are policy-visible there), not just the trained fixture.
        from elspeth.web.interpretation_state import PROMPT_SHIELD_USER_TERM

        view, _snapshot = _profile_view(tmp_path)

        rendered = "\n".join(build_planner_authoring_aids(view)["prompt_shield"]["rules"])
        assert PROMPT_SHIELD_USER_TERM in rendered


class TestRequiredControlAuthoringAids:
    def test_required_selected_controls_teach_first_candidate_wiring(self, tmp_path: Path) -> None:
        from elspeth.contracts.plugin_capabilities import PluginCapability
        from elspeth.web.composer.planner_authoring_aids import _selected_control_profile, required_control_authoring_instruction
        from elspeth.web.interpretation_state import REGISTERED_PIPELINE_DECISION_USER_TERMS

        view, _ = _guardrail_profile_view(tmp_path)
        aids = build_planner_authoring_aids(view)
        assert _selected_control_profile(view, PluginCapability.PROMPT_SHIELD) == ("aws_bedrock_prompt_shield", "prompt-approved")
        assert _selected_control_profile(view, PluginCapability.CONTENT_SAFETY) == ("aws_bedrock_content_safety", "content-approved")
        # Each aid leads with the one instruction the refusal also renders.
        assert aids["prompt_shield"]["rules"][0] == required_control_authoring_instruction(view, PluginCapability.PROMPT_SHIELD)
        assert aids["content_safety"]["rules"][0] == required_control_authoring_instruction(view, PluginCapability.CONTENT_SAFETY)
        # The selected shield takes a list of names only, so the aid names the way that works with one.
        shield_rule = aids["prompt_shield"]["rules"][0]
        assert "Name every row field each LLM prompt reads in required_input_fields" in shield_rule
        assert "consecutive prompt shield steps" in shield_rule
        assert "fields: 'all'" not in shield_rule
        assert aids["review_registry"]["registered_pipeline_decision_user_terms"] == sorted(REGISTERED_PIPELINE_DECISION_USER_TERMS)
        assert "required_control_auto_wired" not in aids["review_registry"]["registered_pipeline_decision_user_terms"]
        # An aliased control is configured through its profile alone.
        for capability in (PluginCapability.PROMPT_SHIELD, PluginCapability.CONTENT_SAFETY):
            assert set(aids[capability.value]) == {"rules"}

    def test_direct_selected_controls_teach_real_configuration(self, tmp_path: Path) -> None:
        from elspeth.contracts.plugin_capabilities import PluginCapability
        from elspeth.web.composer.planner_authoring_aids import _selected_control_profile, required_control_authoring_instruction

        view, _ = _direct_control_view(tmp_path)
        aids = build_planner_authoring_aids(view)
        assert "These shapes validate against the current deployment" not in aids["purpose"]
        assert "deployment_fields" in aids["purpose"]
        assert "ask" in aids["purpose"]
        credential = {"api_key": {"secret_ref": "AZURE_CONTENT_SAFETY_KEY"}}
        expected_options = {
            PluginCapability.PROMPT_SHIELD: credential,
            PluginCapability.CONTENT_SAFETY: {**credential, "thresholds": {"hate": 2, "violence": 2, "sexual": 2, "self_harm": 0}},
        }
        for capability in (PluginCapability.PROMPT_SHIELD, PluginCapability.CONTENT_SAFETY):
            # No operator alias: the aid carries direct options instead of a profile.
            assert _selected_control_profile(view, capability) == (f"azure_{capability.value}", None)
            assert aids[capability.value]["rules"][0] == required_control_authoring_instruction(view, capability)
            # The aid shows only the declared credential and documented posture;
            # the service binding is named for the deployment to fill, with no value.
            assert aids[capability.value]["direct_options"] == expected_options[capability]
            assert aids[capability.value]["deployment_fields"] == ["endpoint"]
            assert set(aids[capability.value]) == {"rules", "direct_options", "deployment_fields"}
        shield_rule = aids["prompt_shield"]["rules"][0]
        assert "Name every row field each LLM prompt reads in required_input_fields" in shield_rule
        assert "fields: 'all'" in shield_rule
        assert "consecutive prompt shield steps" not in shield_rule

    def test_direct_control_rules_do_not_depend_on_option_values(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """Option values travel only in the typed keys: changing them leaves every rule as it was."""
        from elspeth.contracts.plugin_capabilities import PluginCapability

        view, _ = _direct_control_view(tmp_path)
        monkeypatch.setattr(planner_authoring_aids, "_AIDS_MEMO", {})
        before = build_planner_authoring_aids(view)
        other_thresholds = {"hate": 1, "violence": 1, "sexual": 1, "self_harm": 1}
        monkeypatch.setattr(
            planner_authoring_aids, "_DIRECT_CONTROL_POSTURE_DEFAULTS", {"azure_content_safety": {"thresholds": other_thresholds}}
        )
        monkeypatch.setattr(planner_authoring_aids, "_AIDS_MEMO", {})
        after = build_planner_authoring_aids(view)

        for capability in (PluginCapability.PROMPT_SHIELD, PluginCapability.CONTENT_SAFETY):
            assert after[capability.value]["rules"] == before[capability.value]["rules"]
            assert after[capability.value]["deployment_fields"] == ["endpoint"]
        assert after["content_safety"]["direct_options"]["thresholds"] == other_thresholds
        # Control: the documented posture still reaches the worked example.
        exemplar_nodes = after["fork_coalesce"]["set_pipeline_exemplar"]["pipeline"]["nodes"]
        assert all("endpoint" not in node.get("options", {}) for node in exemplar_nodes)
        assert (
            next(node for node in exemplar_nodes if node.get("plugin") == "azure_content_safety")["options"]["thresholds"]
            == other_thresholds
        )

    def test_direct_control_authoring_partitions_every_control_plugin(self) -> None:
        """Every required option of every control plugin is shown, left to the deployment, or authored from the graph; never two."""
        from elspeth.contracts.plugin_capabilities import PluginCapability
        from elspeth.web.composer.planner_authoring_aids import _GRAPH_AUTHORED_CONTROL_FIELDS, direct_control_authoring

        transforms = create_catalog_service().list_transforms()
        controls = [
            plugin
            for plugin in transforms
            if {declaration.capability for declaration in plugin.policy_capabilities}
            & {PluginCapability.PROMPT_SHIELD, PluginCapability.CONTENT_SAFETY}
        ]
        assert {plugin.name for plugin in controls} >= {"azure_prompt_shield", "azure_content_safety"}
        for plugin in controls:
            authoring = direct_control_authoring({"transform": transforms}, plugin.name)
            shown, deployment = set(authoring.options), set(authoring.deployment_fields)
            credentials = {requirement.field for requirement in plugin.secret_requirements}
            required = {field.name for field in plugin.config_fields if field.required} - _GRAPH_AUTHORED_CONTROL_FIELDS
            assert not shown & deployment
            assert not deployment & credentials
            assert shown | deployment | (credentials & required) == required

    def test_a_credential_without_an_inventory_name_is_never_a_deployment_field(self) -> None:
        from elspeth.web.catalog.schemas import PluginSecretRequirement
        from elspeth.web.composer.planner_authoring_aids import direct_control_authoring

        transforms = create_catalog_service().list_transforms()
        shield = next(plugin for plugin in transforms if plugin.name == "azure_prompt_shield")
        assert {requirement.field for requirement in shield.secret_requirements} == {"api_key"}
        unnamed = shield.model_copy(update={"secret_requirements": (PluginSecretRequirement(field="api_key"),)})

        authoring = direct_control_authoring({"transform": [unnamed]}, "azure_prompt_shield")

        assert authoring.deployment_fields == ("endpoint",)
        assert "api_key" not in authoring.options

    @pytest.mark.parametrize("named", [True, False], ids=["inventory-name", "no-inventory-name"])
    def test_a_posture_default_never_overrides_a_credential(self, monkeypatch: pytest.MonkeyPatch, named: bool) -> None:
        from elspeth.web.catalog.schemas import PluginSecretRequirement
        from elspeth.web.composer.planner_authoring_aids import direct_control_authoring

        monkeypatch.setattr(planner_authoring_aids, "_DIRECT_CONTROL_POSTURE_DEFAULTS", {"azure_prompt_shield": {"api_key": {"hate": 2}}})
        transforms = create_catalog_service().list_transforms()
        shield = next(plugin for plugin in transforms if plugin.name == "azure_prompt_shield")
        candidates = ("AZURE_CONTENT_SAFETY_KEY",) if named else ()
        plugin = shield.model_copy(update={"secret_requirements": (PluginSecretRequirement(field="api_key", candidates=candidates),)})

        authoring = direct_control_authoring({"transform": [plugin]}, "azure_prompt_shield")

        expected = {"api_key": {"secret_ref": "AZURE_CONTENT_SAFETY_KEY"}} if named else {}
        assert authoring.options == expected
        assert authoring.deployment_fields == ("endpoint",)

    def test_a_returned_aid_is_independent_of_the_next_one(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        view, _ = _direct_control_view(tmp_path)
        monkeypatch.setattr(planner_authoring_aids, "_AIDS_MEMO", {})
        first = build_planner_authoring_aids(view)
        first["content_safety"]["direct_options"]["thresholds"]["hate"] = 6
        first["content_safety"]["deployment_fields"].append("api_key")
        first["content_safety"]["rules"].append("extra")

        second = build_planner_authoring_aids(view)

        assert second["content_safety"]["direct_options"]["thresholds"]["hate"] == 2
        assert second["content_safety"]["deployment_fields"] == ["endpoint"]
        assert "extra" not in second["content_safety"]["rules"]


class TestSessionRepairGuidance:
    """Prompt-content contracts; provider adherence needs a separate live evaluation."""

    def test_single_variable_comparison_keeps_output_constraints_equal(self) -> None:
        view, _snapshot = _trained_view()
        rules = " ".join(build_planner_authoring_aids(view)["fork_coalesce"]["rules"])

        assert "A/B comparison" in rules
        assert "response_format" in rules
        assert "output_fields" in rules
        assert "same enum values" in rules
        assert "model/profile, sampling settings" in rules
        assert "output field names may differ" in rules

    def test_supplied_prompt_text_cannot_be_silently_normalized(self) -> None:
        view, _snapshot = _trained_view()
        rules = " ".join(build_planner_authoring_aids(view)["user_disclosure"]["rules"])

        assert "Preserve supplied literal prompts character-for-character" in rules
        assert "capitalization, punctuation, and whitespace" in rules

    def test_review_tool_requires_current_pending_site(self) -> None:
        view, _snapshot = _trained_view()
        rules = " ".join(build_planner_authoring_aids(view)["review_registry"]["rules"])

        assert "currently pending" in rules
        assert "already resolved" in rules
        assert "do not re-stage unchanged content" in rules

    def test_fork_cleanup_teaches_mapping_direction(self) -> None:
        view, _snapshot = _trained_view()
        rules = " ".join(build_planner_authoring_aids(view)["fork_coalesce"]["rules"])

        assert "field_mapper mapping keys are existing INPUT fields" in rules
        assert "values are the desired OUTPUT names" in rules

    def test_computed_source_contract_demand_does_not_require_a_persisted_review_row(self) -> None:
        view, _snapshot = _trained_view()
        rules = build_planner_authoring_aids(view)["review_registry"]["rules"]
        source_rules = [rule for rule in rules if "source_data_contract" in rule]

        assert source_rules, "Computed source review must remain reachable under pending-site guidance"
        assert any("no persisted interpretation_requirements row" in rule for rule in source_rules)
        assert any("current missing source fields" in rule for rule in source_rules)
        assert not any("call it only for a currently pending requirement" in rule for rule in rules)

    def test_saved_configuration_does_not_prove_provider_delivery_or_compliance(self) -> None:
        view, _snapshot = _trained_view()
        rules = " ".join(build_planner_authoring_aids(view)["user_disclosure"]["rules"])

        assert "Saved configuration does not prove the provider request bytes" in rules
        assert "provider receipt does not prove model compliance" in rules
        assert "observations, hypotheses, and verified causes" in rules


class TestModelCustody:
    """Suite run 1 G2 (8/8): never-invent had no sanctioned alternative."""

    def test_model_custody_renders_the_live_profile_alias(self, tmp_path: Path) -> None:
        from elspeth.web.composer.planner_authoring_aids import _usable_llm_profile_alias

        view, _snapshot = _profile_view(tmp_path)
        alias = _usable_llm_profile_alias(view)
        assert alias is not None

        rules = " ".join(build_planner_authoring_aids(view)["model_custody"]["rules"])
        assert f"'{alias}'" in rules
        assert "options.profile" in rules
        assert "llm_model_choice" in rules
        assert "list_models" in rules
        assert "Web LLM nodes require options.profile" in rules
        assert "either options.profile or" not in rules

    def test_model_custody_without_a_profile_teaches_discovery_only(self) -> None:
        # The trained fixture serves no llm operator profile: the section must
        # still render and steer to list_models rather than invented slugs.
        view, _snapshot = _trained_view()

        rules = " ".join(build_planner_authoring_aids(view)["model_custody"]["rules"])
        assert "No llm operator profile" in rules
        assert "list_models" in rules
        assert "In Web Composer, report the missing profile." in rules
        assert "Only on local MCP, where the schema allows options.model, use a fresh list_models result" in rules

    def test_llm_output_contract_blesses_one_string_and_multi_query_only(self) -> None:
        view, _snapshot = _trained_view()

        rules = " ".join(build_planner_authoring_aids(view)["llm_output_contract"]["rules"])
        assert "response_field" in rules
        assert "llm_response" in rules
        assert "queries mechanism with per-query output_fields" in rules
        assert "does NOT create row fields" in rules

    def test_known_business_columns_are_declared_at_the_sink_not_left_to_row_one(self) -> None:
        """The planner must not promise a stable output shape and author an observed sink.

        ``guaranteed_fields`` is a producer-presence contract, a coalesce has
        no authored schema option, and a sink consumes rows rather than
        producing them.  The stable CSV header therefore belongs in the
        sink's explicit ``fields`` declaration (with an exact projection when
        the user asked for exactly those columns), never in copied guarantee
        metadata on every downstream component.
        """
        view, _snapshot = _trained_view()

        rules = " ".join(build_planner_authoring_aids(view)["llm_output_contract"]["rules"])
        assert "first accepted row" in rules
        assert "sink schema.fields" in rules
        assert "plugin-free coalesce" in rules
        assert "guaranteed_fields on a sink" in rules

    def test_llm_usage_and_model_columns_are_named_as_operational_not_audit_fields(self) -> None:
        """Runtime row columns must not be conflated with separate audit metadata."""
        view, _snapshot = _trained_view()

        rules = " ".join(build_planner_authoring_aids(view)["llm_output_contract"]["rules"])
        assert "operational row fields" in rules
        assert "_usage / _model audit fields" not in rules


class TestLlmSourceGenerationAid:
    def test_source_only_generation_omits_control_guidance_without_required_safety(self, tmp_path: Path) -> None:
        view, _snapshot = _source_only_profile_view(tmp_path)

        aids = build_planner_authoring_aids(view)
        assert "llm_source_generation" not in aids
        assert "llm_output_contract" not in aids
        assert any(entry["name"] == "llm" for entry in aids["discovery_digest"]["plugins"]["sources"])
        assert all(entry["name"] != "llm" for entry in aids["discovery_digest"]["plugins"]["transforms"])

    def test_source_generation_option_contract_is_discovered_from_the_profile_schema(self, tmp_path: Path) -> None:
        from elspeth.web.composer.discovery_response import admit_discovery_result, serialize_admitted_discovery_result

        view, snapshot = _source_only_profile_view(tmp_path)
        result = _dispatch_tool(
            "get_plugin_schema", {"plugin_type": "source", "name": "llm"}, _empty_state(), view, plugin_snapshot=snapshot
        )
        assert result.success
        serialized = serialize_admitted_discovery_result(admit_discovery_result("get_plugin_schema", result))
        assert "response_field" in serialized
        schema = view.get_schema("source", "llm")
        assert "prompt_template" in schema.json_schema["properties"]
        assert "profile" in schema.json_schema["properties"]

    def test_source_generation_requires_fresh_model_discovery_without_private_bindings(self, tmp_path: Path) -> None:
        view, _snapshot = _source_only_profile_view(tmp_path)

        aids = build_planner_authoring_aids(view)
        guidance = aids["discovery_digest"]["guidance"]
        assert "fresh list_models result" in guidance
        assert "never from training" in guidance
        assert "profile-bound authoring needs no model-catalog lookup" in guidance
        assert "model_catalog" not in aids
        assert "anthropic/claude-sonnet-4.6" not in json.dumps(aids)

    def test_source_generation_requires_discard_when_content_safety_is_required(self, tmp_path: Path) -> None:
        view, _snapshot = _source_only_profile_view(tmp_path, content_safety_required=True)

        rendered = " ".join(build_planner_authoring_aids(view)["llm_source_generation"]["rules"])

        assert "on_validation_failure" in rendered
        assert "discard" in rendered
        assert "REQUIRES" in rendered
        assert "aws_bedrock_content_safety" in rendered
        assert "non-discard source validation exit cannot be placed downstream" in rendered

    def test_source_digest_has_source_profile_alias_and_public_required_options(self, tmp_path: Path) -> None:
        view, _snapshot = _source_only_profile_view(tmp_path)

        digest = discovery_digest(view)
        source = next(entry for entry in digest["sources"] if entry["name"] == "llm")

        assert source["profile_aliases"] == ["sonnet"]
        assert set(source["required_options"]) == {
            "profile",
            "schema",
            "prompt_template",
            "on_validation_failure",
        }
        assert not set(source["required_options"]) & {
            "provider",
            "model",
            "api_key",
            "queries",
            "required_input_fields",
        }


class TestReviewRegistry:
    """Suite run 1 G5: the closed pipeline_decision registry never surfaced at authoring time."""

    def test_registry_quotes_the_registered_terms_verbatim(self) -> None:
        from elspeth.web.interpretation_state import REGISTERED_PIPELINE_DECISION_USER_TERMS

        view, _snapshot = _trained_view()

        section = build_planner_authoring_aids(view)["review_registry"]
        assert section["registered_pipeline_decision_user_terms"] == sorted(REGISTERED_PIPELINE_DECISION_USER_TERMS)

    def test_registry_rules_carry_ownership_economy_override_and_off_vocab_route(self) -> None:
        view, _snapshot = _trained_view()

        rules = " ".join(build_planner_authoring_aids(view)["review_registry"]["rules"])
        # Closed-vocabulary + off-vocab route (G5).
        assert "metadata.description" in rules
        # Economy-override clause: an explicit user instruction does not waive
        # a registered demanded review — the row RECORDS the decision.
        assert "NEVER waived" in rules
        assert "RECORDS" in rules
        # Ownership: backend-owned kinds are never hand-authored (G3).
        assert "auto-stage" in rules
        assert "llm_prompt_template" in rules
        assert "llm_model_choice" in rules

    def test_gate_decision_rule_scopes_its_call_half_to_the_actual_palette(self) -> None:
        """F8: one aid payload, two surfaces, two different palettes.

        These aids ride in the planner request — whose palette carries no
        ``request_interpretation_review``, so obeying an unconditional
        instruction to call it earns a ``tool_not_offered`` refusal — and
        in the compose-loop catalog context, whose palette does carry it. The
        STAGING half is unconditional on both surfaces and stays verbatim; only
        the CALL half is scoped. The conditional clause is shared word-for-word
        with the capability core because both texts ride in the same context,
        and where they overlap they must not disagree.
        """
        from elspeth.web.composer.capability_skill import load_pipeline_capability_core

        view, _snapshot = _trained_view()

        rules = " ".join(build_planner_authoring_aids(view)["review_registry"]["rules"])
        # Word-for-word agreement is about words: collapse the markdown's hard
        # line wrapping before comparing.
        core_flat = " ".join(load_pipeline_capability_core().split())

        # The staging half survives, and the unconditional call is gone.
        assert "user_term gate_condition_authored ON THAT GATE NODE." in rules
        assert "ON THAT GATE NODE and call request_interpretation_review" not in rules
        assert "The row is valid only on a gate node" in rules
        staging = "the staged requirement rides in that gate node's own options."
        assert f"Where your palette carries request_interpretation_review, also call it for that row; where it does not, {staging}" in rules
        assert f"{staging} Review may be automatic or deferred." in rules
        assert (
            "Where your palette carries `request_interpretation_review`, also call it with "
            f'`kind="pipeline_decision"`; where it does not, {staging} Acceptance raises its card.'
        ) in core_flat


class TestOwnershipAlignedExemplars:
    """G3: exemplars must not hand-author backend-auto-staged review rows."""

    def test_exemplar_authors_no_backend_owned_review_rows(self, tmp_path: Path) -> None:
        view, _snapshot = _profile_view(tmp_path)
        args = fork_coalesce_exemplar_args(view)
        assert args is not None

        for node in args["nodes"]:
            requirements = node.get("options", {}).get("interpretation_requirements", [])
            assert all(row["kind"] not in {"llm_prompt_template", "llm_model_choice"} for row in requirements), (
                f"node {node['id']} hand-authors a backend-owned review row"
            )


class TestCoalesceVocabulary:
    """Suite run 1 G7: policy/merge vocab + the inert-input convention."""

    def test_rules_state_the_closed_policy_and_merge_vocabularies(self, tmp_path: Path) -> None:
        view, _snapshot = _profile_view(tmp_path)

        rules = " ".join(build_planner_authoring_aids(view)["fork_coalesce"]["rules"])
        assert "policy require_all, best_effort (requires timeout_seconds), or first" in rules
        assert "merge union or nested" in rules
        assert "quorum/select require fields this surface cannot author" in rules

    def test_exemplar_sets_coalesce_input_to_a_branch_connection(self, tmp_path: Path) -> None:
        view, _snapshot = _profile_view(tmp_path)
        args = fork_coalesce_exemplar_args(view)
        assert args is not None

        coalesce = next(node for node in args["nodes"] if node["node_type"] == "coalesce")
        assert coalesce["input"] in set(coalesce["branches"].values())

    def test_exemplar_does_not_put_a_noop_schema_on_the_structural_coalesce(self, tmp_path: Path) -> None:
        """CoalesceSettings has no schema field; export drops NodeSpec options."""
        view, _snapshot = _profile_view(tmp_path)
        args = fork_coalesce_exemplar_args(view)
        assert args is not None

        coalesce = next(node for node in args["nodes"] if node["node_type"] == "coalesce")
        assert coalesce["options"] == {}


class TestNamedButMissingFile:
    """Suite run 1 singleton: honesty must not lose to fabrication."""

    def test_custody_rules_teach_the_discover_ask_decline_sequence(self) -> None:
        view, _snapshot = _trained_view()

        rules = " ".join(build_planner_authoring_aids(view)["source_custody"]["rules"])
        assert "never uploaded" in rules
        assert "list_blobs" in rules
        assert "named gap" in rules


def test_llm_rules_distinguish_upstream_requirements_from_generated_output_declarations() -> None:
    view, _snapshot = _trained_view()
    rendered = "\n".join(build_planner_authoring_aids(view)["llm_output_contract"]["rules"])
    assert "declares any guaranteed prefixed fields" not in rendered
    assert "STILL required" not in rendered
    assert "required_input_fields names upstream columns" in rendered
    assert "schema.fields can declare output types (ADR-050)" in rendered
    assert "output_fields" in rendered and "downstream" in rendered
    assert "every query supplies" in rendered


class TestRun2PackEdits:
    """Pack pressure-suite run-2 gap closures (G2/G3/G4/G6/G9), pinned.

    Same discipline as the shield rules: product constants imported so the
    taught text can never drift; teaching co-located with the mandate it
    completes (the aids bless multi_query as the only multi-field shape, so
    the aids must also carry that shape's contract).
    """

    def test_llm_output_rules_teach_the_query_definition_contract(self) -> None:
        view, _snapshot = _trained_view()
        rendered = "\n".join(build_planner_authoring_aids(view)["llm_output_contract"]["rules"])
        assert "input_fields" in rendered  # G2: REQUIRED per-query mapping
        assert "'template'" in rendered or '"template"' in rendered  # G2: per-query key is template
        assert "prompt_template" in rendered  # G2: top-level still required
        assert "pool_size and max_capacity_retry_seconds are operator-private" in rendered

    def test_custody_rules_distinguish_file_ids_from_paths(self) -> None:
        view, _snapshot = _trained_view()
        rendered = "\n".join(build_planner_authoring_aids(view)["source_custody"]["rules"])
        assert "options.path" in rendered
        assert "sources.<name>.blob_id" in rendered
        assert "source.blob_id" in rendered

    def test_raw_html_cleanup_rules_require_structured_identity_but_allow_draft_paraphrases(self) -> None:
        from elspeth.web.interpretation_state import (
            RAW_HTML_CLEANUP_REVIEW_DRAFT,
            RAW_HTML_CLEANUP_USER_TERM,
        )

        view, _snapshot = _trained_view()
        rendered = "\n".join(build_planner_authoring_aids(view)["raw_html_cleanup"]["rules"])
        assert RAW_HTML_CLEANUP_USER_TERM in rendered
        assert RAW_HTML_CLEANUP_REVIEW_DRAFT in rendered
        assert "field_mapper" in rendered  # attachment point
        assert "Write the draft in your own words" in rendered
        assert "Example review row:" in rendered
        assert "copy the user_term and draft strings verbatim" not in rendered

    def test_detailed_llm_hints_are_not_copied_into_the_selection_digest(self) -> None:
        view, _snapshot = _trained_view()
        aids = build_planner_authoring_aids(view)
        llm_entry = next(e for e in aids["discovery_digest"]["plugins"]["transforms"] if e["name"] == "llm")
        assert "composer_hints" not in llm_entry

    def test_skill_authoring_exemplar_carries_no_server_review_fields(self) -> None:
        # G5: an exemplar demonstrated the heavy server-side review row
        # (event_id/accepted_value/...) where the authored contract is the
        # short form (canonicalize_authored_node_review_requirements) —
        # three run-2 sims tripled the heavy row identically.
        from elspeth.web.composer.skills import load_skill

        skill = load_skill("pipeline_composer")
        assert '"event_id": null' not in skill
        assert '"accepted_artifact_hash": null' not in skill

    def test_skill_names_the_way_for_a_control_that_takes_a_list_of_names_only(self) -> None:
        from elspeth.web.composer.skills import load_skill

        skill = " ".join(load_skill("pipeline_composer").split())
        assert "Name every row field each model prompt reads in `required_input_fields`" in skill
        assert "put the same fields into the prompt shield directly before it" in skill
        assert "A shield that accepts `fields: 'all'` can use that instead" in skill
        assert "use consecutive prompt shield steps directly before the model" in skill


class TestRun3PackEdits:
    """Pack pressure-suite run-3 closures (P2-rule, E1/E2/E3/E4/E6), pinned."""

    def test_retry_rule_is_profile_form_conditional(self) -> None:
        view, _snapshot = _trained_view()
        rendered = "\n".join(build_planner_authoring_aids(view)["llm_output_contract"]["rules"])
        assert "PROFILE-bound llm node" in rendered
        assert "operator-private" in rendered
        assert "never author pacing or retry options" in rendered
        assert "max_capacity_retry_seconds <=" not in rendered

    def test_shape_selection_rule_replaces_the_fork_preference(self) -> None:
        view, _snapshot = _trained_view()
        rendered = "\n".join(build_planner_authoring_aids(view)["fork_coalesce"]["rules"])
        assert "SHAPE SELECTION" in rendered
        assert "SAME row" in rendered
        assert "compatible node-wide model, system prompt and sampling settings" in rendered
        assert "Preserve requested separate branches even when their input is the same" in rendered

    def test_output_prefix_contract_is_stated(self) -> None:
        view, _snapshot = _trained_view()
        rendered = "\n".join(build_planner_authoring_aids(view)["llm_output_contract"]["rules"])
        assert "<query_key>_<response_field>" in rendered
        assert "<query_key>_<suffix>" in rendered

    def test_http_identity_guidance_is_discovered_from_the_plugin(self) -> None:
        view, snapshot = _trained_view()
        assert "web_scrape_http_identity" not in build_planner_authoring_aids(view)
        result = _dispatch_tool(
            "get_plugin_assistance",
            {"plugin_type": "transform", "plugin_name": "web_scrape"},
            _empty_state(),
            view,
            plugin_snapshot=snapshot,
        )
        assert result.success
        rendered = json.dumps(result.to_dict())
        assert "http.abuse_contact and http.scraping_reason are mandatory" in rendered
        assert "operator must declare them, not the model" in rendered

    def test_llm_digest_entry_carries_the_live_profile_aliases(self, tmp_path: Path) -> None:
        view, _snapshot = _profile_view(tmp_path)
        aids = build_planner_authoring_aids(view)
        llm_entry = next(e for e in aids["discovery_digest"]["plugins"]["transforms"] if e["name"] == "llm")
        assert llm_entry.get("profile_aliases") == ["sonnet"]

    def test_fork_exemplar_stages_its_own_classification_review(self, tmp_path: Path) -> None:
        # run-3 E6: the exemplar's urgency branch authors category semantics;
        # demonstrating it UN-reviewed was imported as precedent to skip
        # review-staging (the run's one leakage incident).
        view, _snapshot = _profile_view(tmp_path)
        args = fork_coalesce_exemplar_args(view)
        assert args is not None
        urgency = next(n for n in args["nodes"] if n["id"] == "assess_urgency")
        rows = urgency["options"]["interpretation_requirements"]
        assert len(rows) == 1
        assert rows[0]["kind"] == "vague_term"
        assert rows[0]["user_term"] == "urgency"
        assert set(rows[0]) == {"kind", "user_term", "draft"}
        parts = urgency["options"]["prompt_template_parts"]
        assert any(p.get("kind") == "interpretation_ref" and p.get("requirement_id") == "urgency:assess_urgency" for p in parts)


class TestRun5PackEdits:
    """Pack pressure-suite run-5 closures — planner-shielding review findings.

    Finding A: the run-4 CLOSED per-query key set (E1) omitted
    ``response_format``, ``max_tokens``, and list-form ``name`` — all valid
    ``QueryDefinition`` keys (``src/elspeth/plugins/transforms/llm/
    multi_query.py``) — so the rule steered planners to omit valid
    configuration or author a list entry validation rejects for a missing
    name.

    Finding B: the digest advertised an active profile-bound llm node's
    operator-private fields (``provider`` et al.) as *required* — the raw
    catalog schema's required set, never projected through the operator
    profile's public schema — steering profile-bound authors toward a
    ``profile_unavailable``/``plugin_unavailable`` rejection guaranteed by
    ``_LLMProfileResolver`` (``src/elspeth/web/plugin_policy/profiles.py``).
    """

    def test_query_definition_rule_permits_the_full_supported_key_set(self) -> None:
        view, _snapshot = _trained_view()
        rendered = "\n".join(build_planner_authoring_aids(view)["llm_output_contract"]["rules"])
        # response_format and max_tokens are real QueryDefinition fields the
        # run-4 closed-set rule forbade by omission.
        assert "response_format" in rendered
        assert "max_tokens" in rendered

    def test_llm_digest_required_options_are_profile_projected_under_an_active_profile(self, tmp_path: Path) -> None:
        view, _snapshot = _profile_view(tmp_path)
        aids = build_planner_authoring_aids(view)
        llm_entry = next(e for e in aids["discovery_digest"]["plugins"]["transforms"] if e["name"] == "llm")
        required = set(llm_entry["required_options"])
        # Operator profile validation rejects these on a profile-bound node —
        # the digest must never advertise them as required.
        assert not required & {"provider", "model", "credential_ref", "api_key", "api_key_secret"}
        assert "profile" in required

    def test_trained_operator_llm_digest_required_options_are_unaffected(self) -> None:
        """The trained-operator (profile-bypassed) view keeps the raw required set."""
        view, _snapshot = _trained_view()
        digest = discovery_digest(view)
        llm_entry = next(e for e in digest["transforms"] if e["name"] == "llm")
        assert set(llm_entry["required_options"]) == {"schema", "provider"}


class TestSession891b7b1eLiveReviewEdits:
    """Live-review session 891b7b1e closures (epic elspeth-cce536a2ba), pinned."""

    def test_llm_output_rules_teach_enum_constrained_join_keys(self) -> None:
        """elspeth-85df4312b7: exact-match consumers get enum output_fields.

        A free-text 'reply with only the category word' prompt fed
        reference_join key_field with on_error: discard — one off-vocabulary
        reply silently drops the row. The API-native constraint existed and
        was untaught, as was the single-prompt field-naming fact (top-level
        output_fields land UNPREFIXED, named exactly by suffix).
        """
        view, _snapshot = _trained_view()
        rendered = "\n".join(build_planner_authoring_aids(view)["llm_output_contract"]["rules"])
        assert "'enum'" in rendered
        assert "reference_join" in rendered
        assert "UNPREFIXED" in rendered
        assert "no normalization" in rendered

    def test_llm_output_rules_steer_any_narrowing_to_type_coerce(self) -> None:
        """elspeth-8762d9b666: narrow at type_coerce, never widen consumers."""
        view, _snapshot = _trained_view()
        rendered = "\n".join(build_planner_authoring_aids(view)["llm_output_contract"]["rules"])
        assert "type_coerce" in rendered
        assert "never by widening" in rendered

    def test_custody_rules_state_full_replacement_source_resupply(self) -> None:
        """elspeth-6cadbff05f: source: null never means 'keep the source'."""
        view, _snapshot = _trained_view()
        rules = build_planner_authoring_aids(view)["source_custody"]["rules"]

        replacement_rule = next(rule for rule in rules if rule.startswith("set_pipeline is a FULL replacement"))
        mutation_rule = next(rule for rule in rules if rule.startswith("ORDINARY/FREEFORM MUTATION SURFACE"))
        proposal_rule = next(rule for rule in rules if rule.startswith("PROPOSAL PLANNER SURFACE"))

        assert "source: null never means" in replacement_rule
        assert "Plugin-backed sources must be preserved" in replacement_rule
        assert "do not assume the current source is blob-bound" in replacement_rule
        assert "source.blob_id only for an existing singular blob-bound source whose block carries one" in replacement_rule
        assert "source.inline_blob only when intentionally supplying new literal data" in replacement_rule

        assert "complete existing `source` configuration" in mutation_rule
        assert "named `sources` map" in mutation_rule
        assert "get_pipeline_state(component='set_pipeline_arguments')" in mutation_rule
        assert "round_trip_unavailable" in mutation_rule
        assert "never fabricate or rebind source custody" in mutation_rule
        assert "advertised narrow patch tool" in mutation_rule
        assert "surface the named gap" in mutation_rule

        assert "current-state context" in proposal_rule
        assert "only tools advertised in this request" in proposal_rule
        assert "never invoke an unadvertised inspection or mutation tool" in proposal_rule
        assert "exact authorable source binding" in proposal_rule
        assert "exact-source/round-trip gap" in proposal_rule
        assert "stop instead of guessing" in proposal_rule

    def test_proposal_planner_custody_rule_names_no_unadvertised_tool(self) -> None:
        """Shared aids must not teach proposal planners calls absent from their palette."""
        from elspeth.web.composer.pipeline_planner import PlannerDiscoveryPolicy, planner_tool_definitions
        from elspeth.web.composer.tools import get_tool_definitions

        view, _snapshot = _trained_view()
        rules = build_planner_authoring_aids(view)["source_custody"]["rules"]
        proposal_rule = next(rule for rule in rules if rule.startswith("PROPOSAL PLANNER SURFACE"))
        registered_names = {definition["name"] for definition in get_tool_definitions()}
        named_tools = {name for name in registered_names if name in proposal_rule}

        policy = PlannerDiscoveryPolicy.initial()
        advertised_names = {
            definition["function"]["name"] for definition in planner_tool_definitions(policy, dialect=ToolContractDialect.NONE)
        }
        assert named_tools <= advertised_names

        assert "get_pipeline_state" not in proposal_rule
        assert "patch_source_options" not in proposal_rule

    def test_custody_verbatim_rule_names_the_user_requested_sample_exception(self) -> None:
        """Planner-authored samples must be an explicit, provenance-preserving exception."""
        view, _snapshot = _trained_view()
        rules = build_planner_authoring_aids(view)["source_custody"]["rules"]

        verbatim_rule = next(rule for rule in rules if rule.startswith("inline_blob.content must be"))
        assert "verbatim source data" in verbatim_rule
        assert "ONLY exception" in verbatim_rule
        assert "user explicitly requested" in verbatim_rule
        assert "planner-authored sample data" in verbatim_rule
        assert "bind it through inline_blob" in verbatim_rule
        assert "invented_source" in verbatim_rule

    def test_custody_rules_demand_first_person_invented_source_narration(self) -> None:
        """elspeth-47eba5cced: fabricated-at-user-request content is self-authored."""
        view, _snapshot = _trained_view()
        rendered = "\n".join(build_planner_authoring_aids(view)["source_custody"]["rules"])
        assert "FIRST PERSON" in rendered
        assert "invented_source" in rendered
        assert "get_blob_content" in rendered

    def test_review_registry_turn_end_promise_is_prompt_template_only(self) -> None:
        """Ordinary no-tool finalization surfaces prompt review, not model choice."""
        view, _snapshot = _trained_view()
        rules = build_planner_authoring_aids(view)["review_registry"]["rules"]

        timing_rules = [rule for rule in rules if "TURN END" in rule or "finalization" in rule]
        assert len(timing_rules) == 1
        assert all("llm_model_choice" not in rule for rule in timing_rules)
        timing_rule = timing_rules[0]
        assert "ordinary no-tool finalization" in timing_rule
        assert "llm_prompt_template" in timing_rule
        assert "not a completion signal" in timing_rule


class TestLlmOnErrorRuleGating:
    """The on_error advice must match what the deployment's controls permit.

    Taught unconditionally, "route on_error to a dedicated quarantine sink"
    contradicted required_control_coverage: an llm node's on_error edge is an
    independent output path, so a quarantine sink on it is rejected, and no
    control transform can be interposed there (on_error may only name a sink
    or 'discard'). Only the GATING is asserted here — which of the two module
    constants is served — never the prose, per project convention.
    """

    def test_recommend_mode_keeps_the_quarantine_sink_advice(self, tmp_path: Path) -> None:
        view, _snapshot = _guardrail_profile_view(tmp_path, control_mode="recommend")

        rules = build_planner_authoring_aids(view)["llm_output_contract"]["rules"]

        assert planner_authoring_aids._LLM_ON_ERROR_QUARANTINE_RULE in rules
        assert not any(rule.startswith("This deployment REQUIRES the") for rule in rules)

    def test_required_mode_serves_the_discard_only_rule(self, tmp_path: Path) -> None:
        view, _snapshot = _guardrail_profile_view(tmp_path, control_mode="required")

        rules = build_planner_authoring_aids(view)["llm_output_contract"]["rules"]

        assert planner_authoring_aids._LLM_ON_ERROR_QUARANTINE_RULE not in rules
        assert planner_authoring_aids._LLM_ON_ERROR_CONTROLLED_RULE_TEMPLATE.format(control="aws_bedrock_content_safety") in rules
        assert planner_authoring_aids._LLM_ON_ERROR_CONTROLLED_TRADEOFF_TEMPLATE.format(control="aws_bedrock_content_safety") in rules

    def test_recommend_mode_carries_no_operator_escalation_rule(self, tmp_path: Path) -> None:
        """The operator escalation only makes sense when the gate is required."""
        view, _snapshot = _guardrail_profile_view(tmp_path, control_mode="recommend")

        rules = build_planner_authoring_aids(view)["llm_output_contract"]["rules"]

        assert not any("operator decision" in rule for rule in rules)

    def test_alias_less_required_control_also_gates_the_rule(self, tmp_path: Path) -> None:
        """Gating follows the control MODE, not how the control is configured."""
        view, _snapshot = _direct_control_view(tmp_path, control_mode="required")

        rules = build_planner_authoring_aids(view)["llm_output_contract"]["rules"]

        assert planner_authoring_aids._LLM_ON_ERROR_QUARANTINE_RULE not in rules
        assert planner_authoring_aids._LLM_ON_ERROR_CONTROLLED_RULE_TEMPLATE.format(control="azure_content_safety") in rules

    def test_deployment_without_a_selected_control_keeps_the_quarantine_advice(self) -> None:
        view, _snapshot = _trained_view()

        rules = build_planner_authoring_aids(view)["llm_output_contract"]["rules"]

        assert planner_authoring_aids._LLM_ON_ERROR_QUARANTINE_RULE in rules


def test_llm_output_contract_rules_teach_row_prefixed_per_query_variables() -> None:
    """Session 94f6f00c: the rule taught per-query templates to "reference plain
    query variables only" while ``LLMConfig._validate_template_variable_bindings``
    rejects a bare ``{{ colour }}`` and demands ``{{ row.colour }}`` (measured both
    ways). The planner's first ``set_pipeline`` followed the teaching and was
    rejected. The teaching must match the validator."""
    rules = "\n".join(planner_authoring_aids._LLM_OUTPUT_CONTRACT_RULES)

    assert "plain query variables" not in rules
    assert "{{ row.<variable> }}" in rules
    assert "input_fields" in rules
    assert "bare {{ <variable> }} is rejected" in rules


def test_content_safety_reuses_complete_controlled_error_contract(tmp_path: Path) -> None:
    view, _ = _direct_control_view(tmp_path)
    rules = build_planner_authoring_aids(view)["content_safety"]["rules"]
    common = planner_authoring_aids._llm_on_error_rules(output_control="azure_content_safety")
    assert all(rule in rules for rule in common)
    assert planner_authoring_aids._LLM_ON_ERROR_QUARANTINE_RULE not in rules
    rendered = "\n".join(rules)
    assert "name the step that closes it to count the row as lost" in rendered and "required-control coverage" in rendered
    assert "Never relax the control or switch execution surfaces" in rendered
    assert REQUIRED_CONTROL_MODE_FACT in rendered
    assert "on_error on a transform, on_validation_failure on a source" in rendered
    assert "relax the control mode" not in rendered and "CLI/batch runtime" not in rendered
    assert "ask the operator" not in rendered


def test_disclosure_teaches_effective_retention_policy_and_grounded_repair() -> None:
    view, _snapshot = _trained_view()
    rules = build_planner_authoring_aids(view)["user_disclosure"]["rules"]
    retention = next(rule for rule in rules if rule.startswith("Explain effective saved failure policies"))
    assert "schema and assistance" in retention and "unsupported" in retention
    assert "require_all_rows=true" in retention and "on_write_failure is still required" in retention
    assert "discard does not override it" in retention and "fail is not a stop enum" in retention
    assert "include_audit_context=true requires require_all_rows=true" in retention
    assert "observed schema, normalized/default headers and mode=write" in retention
    assert "actual run/row/token identity" in retention and "synthesizes no readable business reason" in retention
    assert "Author required readable reasons only from evidence available through a supported producer and processing path" in retention
    assert "If a failure path exposes only an audit reference, disclose that gap" in retention
    assert "do not invent a reason or claim full retention/report compliance" in retention
    assert "Neither option rolls back prior publications" in retention
    assert "require_all merge needs every branch" in retention
