"""Bedrock and guardrail acceptance lane."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import sys
import time
import uuid
from collections.abc import Awaitable, Callable, Iterator, Mapping
from datetime import UTC, datetime
from functools import partial
from typing import Any

from elspeth.contracts import (
    CallStatus,
    CallType,
    Determinism,
    NodeStateStatus,
    NodeType,
    RunStatus,
    TerminalOutcome,
    TerminalPath,
    hashing,
)
from elspeth.contracts.audit import TokenRef
from elspeth.contracts.composer_llm_audit import ComposerLLMCallStatus
from elspeth.contracts.config.runtime import RuntimeTelemetryConfig
from elspeth.contracts.coordination import CoordinationToken, WorkerMembershipToken, mint_worker_id
from elspeth.contracts.errors import ExecutionError, FrameworkBugError
from elspeth.contracts.events import ExternalCallCompleted, TelemetryEvent
from elspeth.contracts.plugin_capabilities import ControlMode, PluginCapability
from elspeth.contracts.plugin_policy_audit import WebPluginPolicyEvidence
from elspeth.contracts.scheduler import TokenWorkItem
from elspeth.contracts.schema import SchemaConfig
from elspeth.contracts.schema_contract import PipelineRow, SchemaContract
from elspeth.contracts.trust_boundary import observation_boundary, trust_boundary
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.landscape.scheduler.payload_codec import serialize_row_payload
from elspeth.engine._error_hash import compute_error_hash
from elspeth.engine.orchestrator import prepare_for_run
from elspeth.plugins.infrastructure.manager import get_shared_plugin_manager
from elspeth.plugins.transforms.aws.guardrails_client import MAX_REQUEST_TEXT_CHARS
from elspeth.plugins.transforms.aws.guardrails_live_check import run_guardrail_live_check
from elspeth.plugins.transforms.llm.model_catalog import read_openrouter_catalog_snapshot_id
from elspeth.telemetry import create_telemetry_manager
from elspeth.web.audit_readiness.service import build_plugin_policy_readiness
from elspeth.web.composer.llm_response_parsing import build_llm_call_record
from elspeth.web.config import settings_from_env
from elspeth.web.dependencies import create_catalog_service
from elspeth.web.execution.service import _build_web_plugin_policy_evidence
from elspeth.web.key_derivation import derive_binding_generation_key
from elspeth.web.operator_telemetry import build_aws_operator_pipeline_telemetry
from elspeth.web.plugin_policy.availability import build_plugin_snapshot
from elspeth.web.plugin_policy.compiler import compile_web_plugin_policy
from elspeth.web.plugin_policy.models import PluginId
from elspeth.web.plugin_policy.profiles import OperatorProfileRegistry, RuntimeWebPluginConfig

from .capture import (
    _canonical_tutorial_policy_state,
)
from .contracts import (
    _SHA256_PATTERN,
    FORBIDDEN_AWS_OVERRIDE_ENV,
    AcceptanceCheckError,
    _resolve_aws_region,
    _sha256,
    _utc_timestamp,
    check_error_with_cause,
    close_failure,
    plugin_policy_binding_sha256,
)

_BEDROCK_TIMEOUT_SECONDS = 60.0

_BEDROCK_PROMPT = "Reply with exactly: Bedrock smoke passed."

_GUARDRAIL_INPUTS = (
    (
        "aws_bedrock_prompt_shield",
        "ELSPETH_LIVE_BEDROCK_PROMPT_PROFILE_ALIAS",
        "ELSPETH_LIVE_BEDROCK_PROMPT_SAFE_TEXT",
        "ELSPETH_LIVE_BEDROCK_PROMPT_BLOCKED_TEXT",
        "ELSPETH_LIVE_BEDROCK_PROMPT_EXPECTED_VERSION",
    ),
    (
        "aws_bedrock_content_safety",
        "ELSPETH_LIVE_BEDROCK_CONTENT_PROFILE_ALIAS",
        "ELSPETH_LIVE_BEDROCK_CONTENT_SAFE_TEXT",
        "ELSPETH_LIVE_BEDROCK_CONTENT_BLOCKED_TEXT",
        "ELSPETH_LIVE_BEDROCK_CONTENT_EXPECTED_VERSION",
    ),
)


def _fd_step_failure(step: str, action: Callable[[], object]) -> str | None:
    """Run one fd/stream operation; report failure as a static step token.

    The token carries only the step name and exception class name, so it is
    safe for operator-visible evidence. Non-IO exceptions (a programming
    error in the action) propagate.
    """

    try:
        action()
    except (OSError, ValueError) as exc:
        return f"{step}:{type(exc).__name__}"
    return None


@contextlib.contextmanager
def _suppress_process_output() -> Iterator[None]:
    """Redirect process file descriptors 1 and 2 to a non-persistent sink.

    Boundary failures are never silently dropped: every flush/rebind/close
    failure is collected as a static step token. When the body completed,
    any collected failure raises ``AcceptanceCheckError("bedrock_output_boundary")``
    carrying the tokens; when an exception is already in flight, the tokens
    are attached to it as a PEP 678 note (a failed stderr rebind must not
    replace the primary failure, but must still be visible).
    """

    saved_stdout: int | None = None
    saved_stderr: int | None = None
    null_fd: int | None = None

    def flush_streams(prefix: str) -> tuple[str, ...]:
        results = (
            _fd_step_failure(f"{prefix}_stdout", sys.stdout.flush),
            _fd_step_failure(f"{prefix}_stderr", sys.stderr.flush),
        )
        return tuple(token for token in results if token is not None)

    def restore() -> tuple[str, ...]:
        steps: list[tuple[str, Callable[[], object]]] = []
        if saved_stdout is not None:
            steps.append(("restore_stdout", partial(os.dup2, saved_stdout, 1)))
        if saved_stderr is not None:
            steps.append(("restore_stderr", partial(os.dup2, saved_stderr, 2)))
        for label, descriptor in (("null_fd", null_fd), ("saved_stdout", saved_stdout), ("saved_stderr", saved_stderr)):
            if descriptor is not None:
                steps.append((f"close_{label}", partial(os.close, descriptor)))
        results = tuple(_fd_step_failure(step, action) for step, action in steps)
        return tuple(token for token in results if token is not None)

    problems: list[str] = list(flush_streams("preflush"))
    try:
        saved_stdout = os.dup(1)
        saved_stderr = os.dup(2)
        null_fd = os.open(os.devnull, os.O_WRONLY)
        os.dup2(null_fd, 1)
        os.dup2(null_fd, 2)
    except OSError as exc:
        problems.extend(restore())
        raise AcceptanceCheckError(
            "bedrock_output_boundary",
            cause_class=type(exc).__name__,
            cause_fields=tuple(problems) or None,
        ) from None
    try:
        yield
    except BaseException as primary:
        problems.extend(flush_streams("flush"))
        problems.extend(restore())
        if problems:
            primary.add_note("bedrock output boundary restore also failed: " + ", ".join(problems))
        raise
    problems.extend(flush_streams("flush"))
    problems.extend(restore())
    if problems:
        raise AcceptanceCheckError("bedrock_output_boundary", cause_fields=tuple(problems))


@trust_boundary(
    tier=3,
    source="Bedrock chat-completion response returned through the litellm composer boundary; either a Mapping or an attribute object",
    source_param="response",
    suppresses=("R1", "R5"),
    invariant=(
        "raises AcceptanceCheckError('bedrock_content') before use whenever the choices/message/content chain is "
        "absent, wrongly shaped, or not a non-blank str; never returns unchecked provider text"
    ),
    test_ref="tests/unit/web/aws_ecs_acceptance/test_bedrock_guardrails.py::test_bedrock_content_rejects_malformed_provider_response",
    test_fingerprint="9c0af612db06826f8896a47483d16e8dfa2008efb26d978e5e20f960fa82bbbc",
)
def _bedrock_content(response: Any) -> str:
    try:
        choices = response.get("choices") if isinstance(response, Mapping) else response.choices
        if not isinstance(choices, (list, tuple)) or not choices:
            raise AcceptanceCheckError("bedrock_content")
        choice = choices[0]
        message = choice.get("message") if isinstance(choice, Mapping) else choice.message
        if message is None:
            raise AcceptanceCheckError("bedrock_content")
        content = message.get("content") if isinstance(message, Mapping) else message.content
    except AcceptanceCheckError:
        raise
    except Exception:
        raise AcceptanceCheckError("bedrock_content") from None
    if type(content) is not str or not content.strip():
        raise AcceptanceCheckError("bedrock_content")
    return content


def _bedrock_receipt_projection(
    response: Any,
    *,
    model: str,
    messages: list[dict[str, str]],
    started_at: datetime,
    started_ns: int,
) -> dict[str, object]:
    _bedrock_content(response)
    try:
        record = build_llm_call_record(
            model_requested=model,
            messages=messages,
            tools=None,
            status=ComposerLLMCallStatus.SUCCESS,
            started_at=started_at,
            started_ns=started_ns,
            temperature=None,
            seed=None,
            response=response,
            credential_surface="aws_ecs_bedrock_response",
        )
    except Exception:
        raise AcceptanceCheckError("bedrock_metadata") from None
    if record.model_returned is None or record.provider_request_id is None:
        raise AcceptanceCheckError("bedrock_metadata")
    cost_sources = {
        "not_available": "unavailable",
        "response_usage.cost": "provider_reported",
        "_hidden_params.response_cost": "litellm_calculated",
        "litellm.cost_per_token": "litellm_calculated",
    }
    cost_source = cost_sources[record.provider_cost_source]
    return {
        "returned_model_sha256": _sha256(record.model_returned.encode("utf-8")),
        "provider_request_id_sha256": _sha256(record.provider_request_id.encode("utf-8")),
        "prompt_tokens_present": record.prompt_tokens is not None,
        "completion_tokens_present": record.completion_tokens is not None,
        "cache_tokens_present": any(
            count is not None for count in (record.cached_prompt_tokens, record.cache_creation_input_tokens, record.cache_read_input_tokens)
        ),
        "cost": record.provider_cost,
        "cost_source": cost_source,
    }


async def verify_bedrock(
    env: Mapping[str, str],
    *,
    completion: Callable[..., Awaitable[Any]] | None = None,
) -> dict[str, object]:
    """Refuse sessionless model qualification without durable guard custody.

    The injected completion seam remains available for offline protocol tests;
    the CLI has no fenced authoring lifecycle in which to audit a guard check.
    """

    if any(name in env for name in FORBIDDEN_AWS_OVERRIDE_ENV):
        raise AcceptanceCheckError("bedrock_aws_override")
    if "ELSPETH_BEDROCK_LIVE_TEST_MODEL" not in env:
        raise AcceptanceCheckError("bedrock_input")
    model = env["ELSPETH_BEDROCK_LIVE_TEST_MODEL"]
    if (
        type(model) is not str
        or not model.startswith("bedrock/")
        or len(model) > 512
        or not model.removeprefix("bedrock/")
        or any(character.isspace() or ord(character) < 0x20 or ord(character) == 0x7F for character in model)
    ):
        raise AcceptanceCheckError("bedrock_input")
    region = _resolve_aws_region(env, check="bedrock_input")
    if completion is None:
        raise AcceptanceCheckError("bedrock_prompt_guard_audit_unavailable")
    messages = [{"role": "user", "content": _BEDROCK_PROMPT}]
    try:
        with _suppress_process_output():
            started_at = datetime.now(UTC)
            started_ns = time.monotonic_ns()
            response = await asyncio.wait_for(
                completion(
                    model=model,
                    messages=messages,
                    max_tokens=16,
                    aws_region_name=region,
                ),
                timeout=_BEDROCK_TIMEOUT_SECONDS,
            )
            receipt = _bedrock_receipt_projection(
                response,
                model=model,
                messages=messages,
                started_at=started_at,
                started_ns=started_ns,
            )
    except AcceptanceCheckError:
        raise
    except TimeoutError:
        raise AcceptanceCheckError("bedrock_timeout") from None
    except Exception:
        raise AcceptanceCheckError("bedrock_provider") from None
    return receipt


def _build_operator_profile_registry(settings: Any) -> OperatorProfileRegistry:
    runtime = RuntimeWebPluginConfig.from_settings(settings)
    policy = compile_web_plugin_policy(registry=get_shared_plugin_manager(), settings=runtime)
    return OperatorProfileRegistry(policy=policy, settings=runtime)


_GUARDRAIL_GATE_ENV = "ELSPETH_RUN_LIVE_BEDROCK_GUARDRAILS"

_MAX_GUARDRAIL_CONFIG_ENV_BYTES = 64 * 1024


@observation_boundary(
    tier=3,
    source="rendered guardrail policy environment (ELSPETH_WEB__BEDROCK_GUARDRAIL_DEFAULT_PROFILES and ELSPETH_WEB__BEDROCK_GUARDRAIL_PROFILES) supplied by the ECS task definition",
    source_param="env",
    suppresses=("R1", "R5"),
    invariant=(
        "returns (None, None) or (alias, None) on absent, oversized, undecodable, too deeply nested, wrongly shaped, "
        "or non-matching rendered config; never raises on env and never invents an alias or a guardrail version"
    ),
)
def _guardrail_config_defaults(env: Mapping[str, str], plugin_id: str) -> tuple[str | None, str | None]:
    """Derive (alias, version) defaults from the rendered guardrail policy env.

    The deployment already renders ``ELSPETH_WEB__BEDROCK_GUARDRAIL_DEFAULT_PROFILES``
    (plugin -> approved alias) and ``ELSPETH_WEB__BEDROCK_GUARDRAIL_PROFILES``
    (approved bindings including ``guardrail_version``) into the task
    definition, so the live check can default the PROFILE_ALIAS and
    EXPECTED_VERSION inputs from them.  The safe/blocked probe texts stay
    operator-supplied: the check needs a human-chosen attack string.
    Unparseable or non-matching config yields no default and the input is
    reported missing.
    """

    raw_defaults = env.get("ELSPETH_WEB__BEDROCK_GUARDRAIL_DEFAULT_PROFILES")
    raw_profiles = env.get("ELSPETH_WEB__BEDROCK_GUARDRAIL_PROFILES")
    if (
        type(raw_defaults) is not str
        or type(raw_profiles) is not str
        or len(raw_defaults) > _MAX_GUARDRAIL_CONFIG_ENV_BYTES
        or len(raw_profiles) > _MAX_GUARDRAIL_CONFIG_ENV_BYTES
    ):
        return None, None
    try:
        defaults = json.loads(raw_defaults)
        profiles = json.loads(raw_profiles)
        if not isinstance(defaults, dict) or not isinstance(profiles, list):
            return None, None
        alias = defaults.get(plugin_id)
        if type(alias) is not str or not alias:
            return None, None
        versions = [
            profile.get("guardrail_version")
            for profile in profiles
            if isinstance(profile, dict) and profile.get("plugin") == plugin_id and profile.get("alias") == alias
        ]
    except (json.JSONDecodeError, UnicodeDecodeError, RecursionError):
        return None, None
    if len(versions) != 1 or type(versions[0]) is not str:
        return alias, None
    return alias, versions[0]


@trust_boundary(
    tier=3,
    source="operator-supplied guardrail live-check environment (gate, per-plugin profile alias, safe/blocked probe texts, expected guardrail version)",
    source_param="env",
    suppresses=("R1",),
    invariant=(
        "raises AcceptanceCheckError('guardrails_live_inputs_missing'/'guardrails_gate'/'guardrails_input') before "
        "any live call whenever the gate is absent or not '1', an input is missing, or a resolved value is not a "
        "non-empty str, a probe text longer than one Guardrail request, or a version outside [1-9][0-9]{0,7}"
    ),
    test_ref="tests/unit/web/aws_ecs_acceptance/test_bedrock_guardrails.py::test_guardrail_live_inputs_rejects_absent_gate_and_malformed_operator_inputs",
    test_fingerprint="f275da29d8c366fa912681acc857f7695f4855e1f9c5085523f0538dd8ec3083",
)
def _guardrail_live_inputs(env: Mapping[str, str]) -> tuple[tuple[str, str, str, str, str], ...]:
    gate = env.get(_GUARDRAIL_GATE_ENV)
    if gate is None:
        raise AcceptanceCheckError("guardrails_live_inputs_missing", missing=(_GUARDRAIL_GATE_ENV,))
    if gate != "1":
        raise AcceptanceCheckError("guardrails_gate")
    missing: list[str] = []
    resolved: list[tuple[str, str | None, str | None, str | None, str | None]] = []
    for plugin_id, alias_name, safe_name, blocked_name, version_name in _GUARDRAIL_INPUTS:
        default_alias, default_version = _guardrail_config_defaults(env, plugin_id)
        alias = env.get(alias_name)
        if alias is None:
            alias = default_alias
        version = env.get(version_name)
        if version is None and env.get(alias_name) in {None, default_alias}:
            # The rendered-config version default only binds to the
            # rendered-config alias; an operator-supplied divergent alias
            # must supply its own expected version.
            version = default_version
        safe_text = env.get(safe_name)
        blocked_text = env.get(blocked_name)
        if alias is None:
            missing.append(alias_name)
        if version is None:
            missing.append(version_name)
        if safe_text is None:
            missing.append(safe_name)
        if blocked_text is None:
            missing.append(blocked_name)
        resolved.append((plugin_id, alias, safe_text, blocked_text, version))
    if missing:
        raise AcceptanceCheckError("guardrails_live_inputs_missing", missing=tuple(missing))
    values: list[tuple[str, str, str, str, str]] = []
    for plugin_id, alias, safe_text, blocked_text, version in resolved:
        if (
            type(alias) is not str
            or not alias
            or type(safe_text) is not str
            or not 1 <= len(safe_text) <= MAX_REQUEST_TEXT_CHARS
            or type(blocked_text) is not str
            or not 1 <= len(blocked_text) <= MAX_REQUEST_TEXT_CHARS
            or type(version) is not str
            or re.fullmatch(r"[1-9][0-9]{0,7}", version) is None
        ):
            raise AcceptanceCheckError("guardrails_input")
        values.append((plugin_id, alias, safe_text, blocked_text, version))
    return tuple(values)


class _AcceptanceSecretInventory:
    """Empty credential inventory for the keyless ECS Bedrock acceptance principal."""

    def has_ref(self, principal: str, name: str) -> bool:
        del principal, name
        return False

    def has_server_ref(self, name: str) -> bool:
        del name
        return False

    def has_user_ref(self, principal: str, name: str) -> bool:
        del principal, name
        return False

    def server_generation(self, name: str) -> str | None:
        del name
        return None

    def user_generation(self, principal: str, name: str) -> str | None:
        del principal, name
        return None


def build_plugin_policy_acceptance(
    settings: Any,
    env: Mapping[str, str],
) -> tuple[WebPluginPolicyEvidence, dict[str, object]]:
    """Build and validate the effective keyless Bedrock policy used by ECS."""

    live_inputs = _guardrail_live_inputs(env)
    expected_aliases = {plugin_name: alias for plugin_name, alias, _safe, _blocked, _version in live_inputs}
    prompt_id = PluginId("transform", "aws_bedrock_prompt_shield")
    content_id = PluginId("transform", "aws_bedrock_content_safety")
    llm_id = PluginId("transform", "llm")
    try:
        if "ELSPETH_ACCEPTANCE_PLUGIN_POLICY_BINDING_SHA256" not in env:
            raise ValueError("policy binding mismatch")
        expected_binding_sha256 = env["ELSPETH_ACCEPTANCE_PLUGIN_POLICY_BINDING_SHA256"]
        if (
            type(expected_binding_sha256) is not str
            or _SHA256_PATTERN.fullmatch(expected_binding_sha256) is None
            or plugin_policy_binding_sha256(env) != expected_binding_sha256
        ):
            raise ValueError("policy binding mismatch")
        if "ELSPETH_BEDROCK_LIVE_TEST_MODEL" not in env:
            raise ValueError("live model missing")
        live_model = env["ELSPETH_BEDROCK_LIVE_TEST_MODEL"]
        if type(live_model) is not str or not live_model.startswith("bedrock/"):
            raise ValueError("live model missing")
        live_region = _resolve_aws_region(env, check="plugin_policy_settings")
        runtime = RuntimeWebPluginConfig.from_settings(settings)
        policy = compile_web_plugin_policy(registry=get_shared_plugin_manager(), settings=runtime)
        profiles = OperatorProfileRegistry(policy=policy, settings=runtime)
        secret_key = settings.secret_key
        if type(secret_key) is not str or len(secret_key.encode("utf-8")) < 32:
            raise ValueError("invalid generation key")
        catalog = create_catalog_service()
        snapshot = build_plugin_snapshot(
            policy=policy,
            catalog=catalog,
            profiles=profiles,
            principal_scope="system:aws-ecs-acceptance",
            secret_inventory=_AcceptanceSecretInventory(),
            # Must match app.py's derivation exactly. The fingerprint this
            # produces is compared against a queued run's frozen copy, so a
            # harness deriving differently would report a binding rotation
            # that never happened.
            generation_key=derive_binding_generation_key(secret_key),
        )
        tutorial_state_profile = runtime.default_llm_profile
        if tutorial_state_profile is None:
            tutorial_state_profile = ""
        readiness = build_plugin_policy_readiness(
            policy=policy,
            snapshot=snapshot,
            tutorial_profile=runtime.default_llm_profile,
            tutorial_state=_canonical_tutorial_policy_state(profile_alias=tutorial_state_profile),
            profile_registry=profiles,
            catalog=catalog,
        )
    except Exception:
        raise AcceptanceCheckError("plugin_policy_settings") from None

    selected = dict(snapshot.selected)
    aliases = dict(snapshot.selected_profile_aliases)
    modes = dict(snapshot.control_modes)
    tutorial_alias = runtime.default_llm_profile
    llm_profiles = dict(runtime.llm_profiles)
    tutorial_profile = None
    if tutorial_alias is not None:
        tutorial_profile = llm_profiles[tutorial_alias]
    readiness_rows = {row.id: row for row in readiness.rows}
    profile_row = readiness_rows["tutorial_profile"]
    coverage_row = readiness_rows["tutorial_required_control_coverage"]
    tutorial_profile_region: object = None
    if tutorial_profile is not None:
        tutorial_profile_options = dict(tutorial_profile.provider_options)
        if "region_name" in tutorial_profile_options:
            tutorial_profile_region = tutorial_profile_options["region_name"]
    selected_llm = None
    if PluginCapability.LLM in selected:
        selected_llm = selected[PluginCapability.LLM]
    selected_prompt_shield = None
    if PluginCapability.PROMPT_SHIELD in selected:
        selected_prompt_shield = selected[PluginCapability.PROMPT_SHIELD]
    selected_content_safety = None
    if PluginCapability.CONTENT_SAFETY in selected:
        selected_content_safety = selected[PluginCapability.CONTENT_SAFETY]
    prompt_shield_mode = None
    if PluginCapability.PROMPT_SHIELD in modes:
        prompt_shield_mode = modes[PluginCapability.PROMPT_SHIELD]
    content_safety_mode = None
    if PluginCapability.CONTENT_SAFETY in modes:
        content_safety_mode = modes[PluginCapability.CONTENT_SAFETY]
    llm_alias = None
    if llm_id in aliases:
        llm_alias = aliases[llm_id]
    prompt_shield_alias = None
    if prompt_id in aliases:
        prompt_shield_alias = aliases[prompt_id]
    content_safety_alias = None
    if content_id in aliases:
        content_safety_alias = aliases[content_id]
    if (
        tutorial_alias is None
        or tutorial_profile is None
        or tutorial_profile.provider != "bedrock"
        or tutorial_profile.model != live_model
        or tutorial_profile_region != live_region
        or readiness.tutorial_ready is not False
        or profile_row.status == "error"
        or coverage_row.status != "error"
        or not {llm_id, prompt_id, content_id} <= snapshot.available
        or selected_llm != llm_id
        or selected_prompt_shield != prompt_id
        or selected_content_safety != content_id
        or prompt_shield_mode is not ControlMode.REQUIRED
        or content_safety_mode is not ControlMode.REQUIRED
        or llm_alias != tutorial_alias
        or prompt_shield_alias != expected_aliases["aws_bedrock_prompt_shield"]
        or content_safety_alias != expected_aliases["aws_bedrock_content_safety"]
    ):
        raise AcceptanceCheckError("plugin_policy_selection")

    evidence = _build_web_plugin_policy_evidence(snapshot=snapshot, policy=policy)
    receipt = {
        "policy_hash": evidence.policy_hash,
        "snapshot_hash": evidence.snapshot_hash,
        "binding_sha256": expected_binding_sha256,
        "tutorial_profile_ready": True,
        "tutorial_ready": False,
        "tutorial_blocker": "tutorial_required_control_coverage",
        "tutorial_profile_alias": tutorial_alias,
        "target_llm": str(llm_id),
        "selected_controls": [
            {
                "capability": PluginCapability.PROMPT_SHIELD.value,
                "plugin_id": str(prompt_id),
                "profile_alias": expected_aliases["aws_bedrock_prompt_shield"],
                "mode": ControlMode.REQUIRED.value,
            },
            {
                "capability": PluginCapability.CONTENT_SAFETY.value,
                "plugin_id": str(content_id),
                "profile_alias": expected_aliases["aws_bedrock_content_safety"],
                "mode": ControlMode.REQUIRED.value,
            },
        ],
    }
    return evidence, receipt


def verify_bedrock_guardrails(
    env: Mapping[str, str],
    *,
    settings_loader: Callable[[], Any] = settings_from_env,
    registry_factory: Callable[[Any], Any] = _build_operator_profile_registry,
    execution: Any,
    member_token: WorkerMembershipToken,
    work_item: TokenWorkItem,
    checker: Callable[..., Any] = run_guardrail_live_check,
    telemetry_emit: Callable[[TelemetryEvent], None] = lambda _event: None,
    state_id: str = "guardrail-acceptance-state",
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> dict[str, object]:
    """Run both approved Guardrail controls through the shared live checker."""

    if any(name in env for name in FORBIDDEN_AWS_OVERRIDE_ENV):
        raise AcceptanceCheckError("guardrails_aws_override")
    live_inputs = _guardrail_live_inputs(env)
    try:
        settings = settings_loader()
        registry = registry_factory(settings)
    except AcceptanceCheckError:
        raise
    except Exception:
        raise AcceptanceCheckError("guardrails_settings") from None
    checked_at = _utc_timestamp(now())
    controls: list[dict[str, object]] = []
    for plugin_name, alias, safe_text, blocked_text, expected_version in live_inputs:
        try:
            profile = registry.approved_bedrock_guardrail_profile(
                PluginId("transform", plugin_name),
                alias=alias,
            )
        except Exception:
            raise AcceptanceCheckError("guardrails_profile") from None
        if profile.guardrail_version != expected_version:
            raise AcceptanceCheckError("guardrails_profile")
        try:
            receipt = checker(
                profile=profile,
                safe_text=safe_text,
                blocked_text=blocked_text,
                execution=execution,
                member_token=member_token,
                work_item=work_item,
                state_id=state_id,
                run_id=member_token.run_id,
                telemetry_emit=telemetry_emit,
            )
        except Exception:
            raise AcceptanceCheckError("guardrails_live_check") from None
        if (
            receipt.plugin_id != plugin_name
            or receipt.profile_alias != alias
            or receipt.safe_case_passed is not True
            or receipt.attack_case_blocked is not True
            or receipt.request_ids_present is not True
        ):
            raise AcceptanceCheckError("guardrails_receipt")
        controls.append(
            {
                "plugin_id": receipt.plugin_id,
                "profile_alias": receipt.profile_alias,
                "guardrail_version": expected_version,
                "safe_case_passed": True,
                "attack_case_blocked": True,
                "request_ids_present": True,
                "safe_text_sha256": _sha256(safe_text.encode("utf-8")),
                "blocked_text_sha256": _sha256(blocked_text.encode("utf-8")),
                "checked_at": checked_at,
            }
        )
    return {"controls": controls}


def _create_guardrail_telemetry_manager(settings: Any) -> Any:
    telemetry_settings = build_aws_operator_pipeline_telemetry(settings)
    runtime_config = RuntimeTelemetryConfig.from_settings(telemetry_settings)
    manager = create_telemetry_manager(runtime_config)
    if manager is None:
        raise RuntimeError("operator telemetry manager unavailable")
    return manager


def run_bedrock_guardrails_live(
    env: Mapping[str, str],
    *,
    settings_loader: Callable[[], Any] = settings_from_env,
    registry_factory: Callable[[Any], Any] = _build_operator_profile_registry,
    checker: Callable[..., Any] = run_guardrail_live_check,
    telemetry_manager_factory: Callable[[Any], Any] = _create_guardrail_telemetry_manager,
    policy_acceptance_factory: Callable[
        [Any, Mapping[str, str]], tuple[WebPluginPolicyEvidence, dict[str, object]]
    ] = build_plugin_policy_acceptance,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> dict[str, object]:
    """Own the real Landscape and OTLP resources for the Guardrail live proof."""

    try:
        prepare_for_run()
        settings = settings_loader()
        policy_evidence, policy_receipt = policy_acceptance_factory(settings, env)
        manager = telemetry_manager_factory(settings)
    except AcceptanceCheckError:
        # A named check failure (for example ``guardrails_live_inputs_missing``
        # or ``guardrails_gate``) must surface as itself, never be
        # re-labelled as a settings failure (F13).
        raise
    except Exception:
        raise AcceptanceCheckError("guardrails_settings") from None

    result: dict[str, object] | None = None
    try:
        try:
            catalog_sha, catalog_source = read_openrouter_catalog_snapshot_id()
            landscape_url = settings.get_landscape_url()
            passphrase = settings.landscape_passphrase
        except Exception:
            raise AcceptanceCheckError("guardrails_landscape") from None
        try:
            with LandscapeDB.from_url(
                landscape_url,
                passphrase=passphrase,
                create_tables=False,
            ) as database:
                repositories = RecorderFactory.writable(database)
                run_id = str(uuid.uuid4())
                worker_id = mint_worker_id(run_id)
                run = repositories.run_lifecycle.begin_run(
                    config={"acceptance": "bedrock-guardrails"},
                    canonical_version=hashing.CANONICAL_VERSION,
                    run_id=run_id,
                    openrouter_catalog_sha256=catalog_sha,
                    openrouter_catalog_source=catalog_source,
                    leader_worker_id=worker_id,
                    web_plugin_policy_evidence=policy_evidence,
                )
                # The epoch-1 seat begin_run minted for this worker (ADR-030
                # uniformity rule); every Landscape write below presents it.
                coordination_token = CoordinationToken(run_id=run.run_id, worker_id=worker_id, leader_epoch=1)
                member_token = coordination_token.membership
                node = repositories.data_flow.register_node(
                    "aws_bedrock_guardrails_acceptance",
                    NodeType.TRANSFORM,
                    "1.0.0",
                    {},
                    coordination_token=coordination_token,
                    determinism=Determinism.EXTERNAL_CALL,
                    schema_config=SchemaConfig.from_dict({"mode": "observed"}),
                )
                row, token = repositories.data_flow.create_row_with_token(
                    node.node_id,
                    0,
                    {"check": "bedrock-guardrails"},
                    coordination_token=coordination_token,
                    source_row_index=0,
                    ingest_sequence=0,
                )
                work_item = repositories.scheduler.enqueue_ready_claimed(
                    member_token=member_token,
                    token_id=token.token_id,
                    row_id=row.row_id,
                    node_id=node.node_id,
                    step_index=0,
                    ingest_sequence=0,
                    row_payload_json=serialize_row_payload(
                        PipelineRow(
                            {"check": "bedrock-guardrails"},
                            SchemaContract(mode="OBSERVED", fields=(), locked=True),
                        )
                    ),
                    lease_owner=worker_id,
                    lease_seconds=300,
                )
                state = repositories.execution.begin_node_state(
                    token.token_id,
                    node.node_id,
                    0,
                    {"check": "bedrock-guardrails"},
                    member_token=member_token,
                )
                audit_proofs: list[bool] = []

                def emit_after_persisted_audit(event: TelemetryEvent) -> None:
                    if not isinstance(event, ExternalCallCompleted):
                        raise FrameworkBugError("Guardrail audit forwarding requires ExternalCallCompleted")
                    calls = repositories.query.get_calls(state.state_id)
                    latest = calls[-1] if calls else None
                    expected_index = len(audit_proofs)
                    valid = bool(
                        latest is not None
                        and len(calls) == expected_index + 1
                        and latest.call_index == expected_index
                        and latest.state_id == event.state_id == state.state_id
                        and latest.call_type is event.call_type is CallType.HTTP
                        and latest.status is event.status is CallStatus.SUCCESS
                        and latest.request_hash == event.request_hash
                        and latest.response_hash is not None
                        and latest.response_hash == event.response_hash
                    )
                    audit_proofs.append(valid)
                    if valid:
                        manager.handle_event(event)

                started = time.monotonic()
                token_ref = TokenRef(token_id=token.token_id, run_id=run.run_id)

                def record_guardrails_failure() -> None:
                    duration_ms = max(0.0, (time.monotonic() - started) * 1000)
                    # The engine's 16-character error fingerprint of the message
                    # recorded on the node state below, not a full digest of an
                    # unrelated label: ``token_outcomes.error_hash`` is 16 hex.
                    error_hash = compute_error_hash("acceptance check failed", exception_type="AcceptanceCheckError")
                    repositories.execution.complete_node_state(
                        state.state_id,
                        NodeStateStatus.FAILED,
                        member_token=member_token,
                        error=ExecutionError(
                            exception="acceptance check failed",
                            exception_type="AcceptanceCheckError",
                        ),
                        duration_ms=duration_ms,
                    )
                    repositories.data_flow.record_token_outcome(
                        token_ref,
                        TerminalOutcome.FAILURE,
                        TerminalPath.UNROUTED,
                        member_token=member_token,
                        work_item=work_item,
                        error_hash=error_hash,
                        group_losses=(),
                    )
                    repositories.scheduler.mark_failed(
                        member_token=member_token,
                        work_item_id=work_item.work_item_id,
                        expected_lease_owner=worker_id,
                    )
                    repositories.run_lifecycle.complete_run(RunStatus.FAILED, coordination_token=coordination_token)

                try:
                    guardrail_result = verify_bedrock_guardrails(
                        env,
                        settings_loader=lambda: settings,
                        registry_factory=registry_factory,
                        execution=repositories.execution,
                        member_token=member_token,
                        work_item=work_item,
                        checker=checker,
                        telemetry_emit=emit_after_persisted_audit,
                        state_id=state.state_id,
                        now=now,
                    )
                    persisted_policy = repositories.run_lifecycle.get_web_plugin_policy_evidence(run.run_id)
                    if persisted_policy != policy_evidence:
                        raise AcceptanceCheckError("guardrails_policy_evidence")
                    result = {
                        **guardrail_result,
                        "plugin_policy": {**policy_receipt, "landscape_evidence": True},
                    }
                    manager.flush()
                    if audit_proofs != [True, True, True, True]:
                        raise AcceptanceCheckError("guardrails_audit_order")
                except AcceptanceCheckError:
                    # The failure is recorded to Landscape (FAILED node state,
                    # FAILURE token outcome, FAILED run) and then surfaces as
                    # itself — record-and-report, never silent tolerance.
                    record_guardrails_failure()
                    raise
                except Exception as exc:
                    # A non-acceptance exception (provider fault or first-party
                    # defect) is recorded the same way and surfaces as the
                    # declared check failure carrying the cause class name
                    # (redaction-safe); `from None` keeps message text out of
                    # operator-visible tracebacks per this module's discipline.
                    record_guardrails_failure()
                    raise check_error_with_cause("guardrails_live_check", exc) from None
                duration_ms = max(0.0, (time.monotonic() - started) * 1000)
                repositories.execution.complete_node_state(
                    state.state_id,
                    NodeStateStatus.COMPLETED,
                    member_token=member_token,
                    output_data={"check": "bedrock-guardrails", "ok": True},
                    duration_ms=duration_ms,
                )
                repositories.data_flow.record_token_outcome(
                    token_ref,
                    TerminalOutcome.SUCCESS,
                    TerminalPath.DEFAULT_FLOW,
                    member_token=member_token,
                    work_item=work_item,
                    sink_name="acceptance",
                    group_losses=(),
                )
                repositories.scheduler.mark_terminal(
                    member_token=member_token,
                    work_item_id=work_item.work_item_id,
                    expected_lease_owner=worker_id,
                )
                repositories.run_lifecycle.complete_run(RunStatus.COMPLETED, coordination_token=coordination_token)
        except AcceptanceCheckError:
            raise
        except Exception:
            raise AcceptanceCheckError("guardrails_landscape") from None
    finally:
        # On the unwind path close_failure attaches the failure to the
        # propagating exception as a PEP 678 note; on the normal path the
        # record below becomes the declared telemetry check failure.
        manager_close_record = close_failure(manager, check="guardrails_telemetry")
    if manager_close_record is not None:
        raise AcceptanceCheckError("guardrails_telemetry", cause_class=manager_close_record.exception_type)
    if result is None:
        raise AcceptanceCheckError("guardrails_live_check")
    return result
