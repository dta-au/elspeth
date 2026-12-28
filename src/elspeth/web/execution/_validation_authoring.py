"""Authored-state phases for execution validation.

Every function returns immutable evidence.  The validation runner is the sole
owner of check ordering and ledger mutation.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from pydantic import TypeAdapter
from pydantic import ValidationError as PydanticValidationError

from elspeth.contracts.composer_paths import McpConfiguredRootAuthority
from elspeth.contracts.plugin_semantics import SemanticEdgeContract, SemanticOutcome, UnknownSemanticPolicy
from elspeth.contracts.secrets import AdmittedSecretSites, SecretScope, WebSecretResolver
from elspeth.contracts.trust_boundary import observation_boundary
from elspeth.core.secrets import (
    collect_credential_field_violations,
    deferred_secret_names,
    parse_secret_ref_marker,
    secret_env_ref_name,
)
from elspeth.plugins.infrastructure.manager import http_fetch_transform_names
from elspeth.web.catalog.protocol import CatalogService
from elspeth.web.composer._semantic_validator import validate_semantic_contracts
from elspeth.web.composer.state import (
    CompositionState,
    ValidationEntry,
    _batch_aware_placement_error,
    _batch_aware_required_input_fields_error,
    _batch_distribution_profile_value_field_entries,
)
from elspeth.web.execution._semantic_helpers import (
    assistance_suggestion_for,
    semantic_affected_component_id,
    semantic_component_attribution,
    serialize_semantic_contracts,
)
from elspeth.web.execution._validation_materialization import _source_policy_component_id
from elspeth.web.execution._validation_model import (
    AuthoredValidatedState,
    InterpretationValidatedState,
    PhaseFailure,
    PhaseReport,
    PolicyLoweredState,
    SecretValidatedState,
    _blocked_readiness,
)
from elspeth.web.execution.schemas import (
    CHECK_BATCH_TRANSFORM_OPTIONS,
    CHECK_INTERPRETATION_REVIEW,
    CHECK_OPERATOR_PROFILE_OPTIONS,
    CHECK_OUTCOME_SECRET_REFS_NO_REFS,
    CHECK_OUTCOME_SECRET_REFS_RESOLVED,
    CHECK_OUTCOME_SECRET_REFS_SKIPPED_NO_SERVICE,
    CHECK_OUTCOME_SECRET_REFS_UNRESOLVED,
    CHECK_PATH_ALLOWLIST,
    CHECK_PLUGIN_ENABLEMENT,
    CHECK_REQUIRED_CONTROL_AVAILABILITY,
    CHECK_REQUIRED_CONTROL_COVERAGE,
    CHECK_SECRET_REFS,
    CHECK_SEMANTIC_CONTRACTS,
    CHECK_WEB_FETCH_RESOURCE_POLICY,
    CHECK_WEB_SCRAPE_NETWORK_POLICY,
    ValidationCheck,
    ValidationCheckName,
    ValidationError,
)
from elspeth.web.execution.secret_sites import (
    SecretSiteAdmission,
    SecretSiteRefusal,
    admit_secret_sites,
    unauthorized_wirings_without_service,
)
from elspeth.web.interpretation_state import (
    INTERPRETATION_REVIEW_PENDING_CODE,
    InterpretationReviewPending,
    InterpretationReviewSite,
    materialize_state_for_authoring,
    materialize_state_for_execution,
)
from elspeth.web.paths import is_local_path_value, require_mcp_root_context
from elspeth.web.plugin_policy.models import PluginAvailabilitySnapshot
from elspeth.web.plugin_policy.profiles import OperatorProfileRegistry
from elspeth.web.plugin_policy.validation import PolicyValidationStage, validate_plugin_policy
from elspeth.web.secrets.ref_policy import (
    allowed_secret_ref_fields_text,
)
from elspeth.web.secrets.service import ScopedSecretResolver
from elspeth.web.secrets.wiring_policy import SecretWiringPolicy

_PLUGIN_POLICY_CHECKS: tuple[tuple[PolicyValidationStage, ValidationCheckName], ...] = (
    ("plugin_enablement", CHECK_PLUGIN_ENABLEMENT),
    ("operator_profile_options", CHECK_OPERATOR_PROFILE_OPTIONS),
    ("required_control_availability", CHECK_REQUIRED_CONTROL_AVAILABILITY),
    ("required_control_coverage", CHECK_REQUIRED_CONTROL_COVERAGE),
)
_DEFAULT_PLUGIN_POLICY_SUGGESTION = "Choose an available plugin or repair the required control path, then validate again."

_WEB_HTTP_FETCH_MAX_TIMEOUT_SECONDS = 30
_WEB_HTTP_FETCH_MAX_BODY_BYTES = 10 * 1024 * 1024
_WEB_HTTP_FETCH_MAX_REQUEST_BODY_BYTES = 10 * 1024 * 1024
_WEB_HTTP_FETCH_INT_ADAPTER: TypeAdapter[int] = TypeAdapter(int)


@dataclass(frozen=True, slots=True)
class _ParsedResourceLimit:
    value: int | None
    error: ValidationError | None

    def __post_init__(self) -> None:
        if (self.value is None) == (self.error is None):
            raise ValueError("_ParsedResourceLimit requires exactly one of value or error")


def _parse_resource_limit(
    raw_value: object,
    *,
    component_id: str,
    plugin_name: str,
    option_name: str,
    maximum: int,
) -> _ParsedResourceLimit:
    """Parse one Pydantic-derived web limit into an explicit typed outcome."""
    try:
        value = _WEB_HTTP_FETCH_INT_ADAPTER.validate_python(raw_value)
    except PydanticValidationError:
        return _ParsedResourceLimit(
            value=None,
            error=ValidationError(
                component_id=component_id,
                component_type="transform",
                message=f"{plugin_name}.http.{option_name} must be an integer; got {type(raw_value).__name__}.",
                suggestion=f"Set {plugin_name}.http.{option_name} to an integer from 0 to {maximum}.",
                error_code="web_fetch_resource_config_invalid",
            ),
        )
    return _ParsedResourceLimit(value=value, error=None)


def _path_value_failure(
    *,
    component_id: str,
    component_type: str,
    option_name: str,
    detail: str,
    mcp_root_authority: McpConfiguredRootAuthority | None = None,
) -> PhaseFailure:
    """Return the canonical typed failure for one malformed authored path."""
    return PhaseFailure(
        passed_checks=(),
        failed_check=ValidationCheck(
            name=CHECK_PATH_ALLOWLIST,
            passed=False,
            detail=detail,
            affected_nodes=(),
            outcome_code=None,
        ),
        errors=(
            ValidationError(
                component_id=component_id,
                component_type=component_type,
                message=detail,
                suggestion=f"Set {option_name} to a nonempty string path without NUL within the configured data root."
                if mcp_root_authority is not None
                else f"Set {option_name} to a valid path within this session's allowed directories.",
                error_code=None,
            ),
        ),
        readiness=_blocked_readiness(
            code="path_allowlist",
            detail=detail,
            component_id=component_id,
            component_type=component_type,
        ),
    )


@observation_boundary(
    tier=3,
    source="composer-authored nodes and options entering plugin-policy validation",
    source_param="state",
    suppresses=("R1", "R5"),
    invariant="returns typed policy evidence or a typed validation failure for unsupported authored values",
)
def lower_plugin_policy(
    state: CompositionState,
    *,
    plugin_snapshot: PluginAvailabilitySnapshot,
    profile_registry: OperatorProfileRegistry | None,
    catalog: CatalogService,
) -> PhaseReport[PolicyLoweredState] | PhaseFailure:
    """Run the four plugin-policy stages and return the executable state."""
    # Deliberately transform-only: rowless LLM sources do not mint row prompt
    # or model-choice interpretation reviews.
    operator_resolved_model_node_ids = frozenset(
        node.id for node in state.nodes if node.plugin == "llm" and isinstance(node.options.get("profile"), str)
    )
    policy_result = validate_plugin_policy(
        state,
        snapshot=plugin_snapshot,
        profile_registry=profile_registry,
        catalog=catalog,
    )
    passed_checks: list[ValidationCheck] = []
    for stage, check_name in _PLUGIN_POLICY_CHECKS:
        stage_findings = policy_result.findings_for(stage)
        check = ValidationCheck(
            name=check_name,
            passed=not stage_findings,
            detail=f"{len(stage_findings)} plugin policy finding(s)." if stage_findings else f"{check_name} passed.",
            affected_nodes=tuple(dict.fromkeys(finding.component_id for finding in stage_findings if finding.component_id is not None)),
            outcome_code=None,
        )
        if stage_findings:
            first_finding = stage_findings[0]
            return PhaseFailure(
                passed_checks=tuple(passed_checks),
                failed_check=check,
                errors=tuple(
                    ValidationError(
                        component_id=item.component_id,
                        component_type=item.component_type,
                        message=item.message,
                        suggestion=item.suggestion if item.suggestion is not None else _DEFAULT_PLUGIN_POLICY_SUGGESTION,
                        error_code=item.error_code,
                    )
                    for item in stage_findings
                ),
                readiness=_blocked_readiness(
                    code=first_finding.error_code,
                    detail=first_finding.message,
                    component_id=first_finding.component_id,
                    component_type=first_finding.component_type,
                ),
            )
        passed_checks.append(check)
    return PhaseReport(
        artifact=PolicyLoweredState(
            authored_state=state,
            state=policy_result.executable_state,
            operator_profile_secret_references=policy_result.operator_profile_secret_references,
            profiled_s3_audit_identities=policy_result.profiled_s3_audit_identities,
            profiled_textract_audit_identities=policy_result.profiled_textract_audit_identities,
            operator_resolved_model_node_ids=operator_resolved_model_node_ids,
        ),
        checks=tuple(passed_checks),
    )


@observation_boundary(
    tier=3,
    source="composer-authored source, sink, and provider path options",
    source_param="policy",
    suppresses=("R1", "R5"),
    invariant="returns typed path-policy evidence or a typed validation failure; external path values do not escape unvalidated",
)
def validate_path_policy(
    policy: PolicyLoweredState,
    *,
    data_dir: Path,
    session_id: str | None,
    mcp_root_authority: McpConfiguredRootAuthority | None = None,
) -> PhaseReport[PolicyLoweredState] | PhaseFailure:
    """Validate authored source, sink, and nested provider paths.

    Deliberately stricter than its pre-split origin in two ways, both
    fail-closed: a non-string path option value is a structured
    ``path_allowlist`` rejection (the origin passed it into
    ``resolve_data_path`` and surfaced an uncaught exception as a 500), and
    ``OSError``/``TypeError``/``ValueError`` from path resolution likewise
    become structured rejections. All three authored path key sets are
    single-string-valued, so for composer-authored (JSON-derived) state this
    only converts crashes into diagnoses — it admits nothing new.
    """
    from elspeth.web.paths import (
        NESTED_LOCAL_PATH_OPTION_KEYS,
        SINK_LOCAL_PATH_OPTION_KEYS,
        SOURCE_LOCAL_PATH_OPTION_KEYS,
        allowed_sink_directories,
        allowed_source_directories,
        resolve_data_path,
        resolve_sink_data_path,
    )

    require_mcp_root_context(mcp_root_authority, data_dir=data_dir, session_id=session_id)
    state = policy.state
    data_dir_text = str(data_dir)
    allowed_source_dirs = (
        (mcp_root_authority.root,) if mcp_root_authority is not None else allowed_source_directories(data_dir_text, session_id=session_id)
    )
    allowed_sink_dirs = (
        (mcp_root_authority.root,) if mcp_root_authority is not None else allowed_sink_directories(data_dir_text, session_id=session_id)
    )
    path_checked = False

    for source_name, source in state.sources.items():
        source_options = dict(source.options)
        source_component = _source_policy_component_id(source_name)
        for key in SOURCE_LOCAL_PATH_OPTION_KEYS:
            if key not in source_options:
                continue
            value = source_options[key]
            if not is_local_path_value(value):
                return _path_value_failure(
                    component_id=source_component,
                    component_type="source",
                    option_name=key,
                    mcp_root_authority=mcp_root_authority,
                    detail=f"Source '{source_name}' {key} must be a string path; got {type(value).__name__}",
                )
            path_checked = True
            try:
                resolved = resolve_data_path(value, data_dir_text)
            except (OSError, TypeError, ValueError):
                return _path_value_failure(
                    component_id=source_component,
                    component_type="source",
                    option_name=key,
                    mcp_root_authority=mcp_root_authority,
                    detail=f"Source '{source_name}' {key} is not a valid path",
                )
            if not any(resolved.is_relative_to(directory) for directory in allowed_source_dirs):
                return PhaseFailure(
                    passed_checks=(),
                    failed_check=ValidationCheck(
                        name=CHECK_PATH_ALLOWLIST,
                        passed=False,
                        detail=f"Source '{source_name}' {key} '{value}' is outside allowed source directories",
                        affected_nodes=(source_component,),
                        outcome_code=None,
                    ),
                    errors=(
                        ValidationError(
                            component_id=source_component,
                            component_type="source",
                            message=f"Path traversal blocked: source '{source_name}' {key}='{value}' resolves outside allowed directories",
                            suggestion="Use a file within the configured data root."
                            if mcp_root_authority is not None
                            else "Use a file within the blobs directory.",
                            error_code=None,
                        ),
                    ),
                    readiness=_blocked_readiness(
                        code="path_allowlist",
                        detail=f"source '{source_name}' {key} resolves outside allowed source directories",
                        component_id=source_component,
                        component_type="source",
                    ),
                )

    for output in state.outputs:
        for key in SINK_LOCAL_PATH_OPTION_KEYS:
            if key not in output.options:
                continue
            value = output.options[key]
            if not is_local_path_value(value):
                return _path_value_failure(
                    component_id=output.name,
                    component_type="sink",
                    option_name=key,
                    mcp_root_authority=mcp_root_authority,
                    detail=f"Sink '{output.name}' {key} must be a string path; got {type(value).__name__}",
                )
            path_checked = True
            try:
                resolved = (
                    resolve_data_path(value, data_dir_text)
                    if mcp_root_authority is not None
                    else resolve_sink_data_path(value, data_dir_text, session_id=session_id)
                )
            except (OSError, TypeError, ValueError):
                return _path_value_failure(
                    component_id=output.name,
                    component_type="sink",
                    option_name=key,
                    mcp_root_authority=mcp_root_authority,
                    detail=f"Sink '{output.name}' {key} is not a valid path",
                )
            if not any(resolved.is_relative_to(directory) for directory in allowed_sink_dirs):
                return PhaseFailure(
                    passed_checks=(),
                    failed_check=ValidationCheck(
                        name=CHECK_PATH_ALLOWLIST,
                        passed=False,
                        detail=f"Sink '{output.name}' {key} '{value}' is outside allowed output directories",
                        affected_nodes=(),
                        outcome_code=None,
                    ),
                    errors=(
                        ValidationError(
                            component_id=output.name,
                            component_type="sink",
                            message=f"Path traversal blocked: sink '{output.name}' {key}='{value}' resolves outside allowed directories",
                            suggestion="Use a path within the configured data root."
                            if mcp_root_authority is not None
                            else "Use a path within this session's output or blob subtree.",
                            error_code=None,
                        ),
                    ),
                    readiness=_blocked_readiness(
                        code="path_allowlist",
                        detail=f"sink {output.name} {key} resolves outside allowed output directories",
                        component_id=output.name,
                        component_type="sink",
                    ),
                )

    # Every PLUGIN-BEARING node (elspeth-df8082552d). This gate is
    # OPTION-shaped — it keys on ``provider_config`` presence, never on the
    # plugin name — so ``node_type`` was the sole limiter and a collector or
    # aggregation carrying a traversal ``persist_directory`` passed silently.
    # Measured before the fix, with a transform control: transform ->
    # "Path traversal blocked"; aggregation and collector -> gate SILENT.
    #
    # ``node.plugin is None`` rather than a node-kind set: only a node that
    # hosts a plugin can have that plugin act on the path, and this adds no
    # fifth restatement of the node-kind vocabulary (elspeth-b3117ec3ac).
    # Structural kinds already refuse a stray ``provider_config`` at composer
    # validation (gate_config_invalid, coalesce_config_invalid, the queue
    # option allowlist, row_union's empty-options rule), so skipping them here
    # is deliberate: this gate would only restate that refusal for an option
    # no plugin reads.
    #
    # The gate fires on the RESOLVED PATH, not on the option's presence — an
    # in-subtree persist_directory passes on every node kind — so widening
    # the subject set cannot over-reject a legitimate pipeline.
    for node in state.nodes:
        if node.plugin is None:
            continue
        provider_config = node.options["provider_config"] if "provider_config" in node.options else None
        if not isinstance(provider_config, Mapping):
            continue
        for key in NESTED_LOCAL_PATH_OPTION_KEYS:
            value = provider_config.get(key)
            if value is None:
                continue
            if not is_local_path_value(value):
                return _path_value_failure(
                    component_id=node.id,
                    component_type="transform",
                    option_name=key,
                    mcp_root_authority=mcp_root_authority,
                    detail=f"{node.node_type.capitalize()} '{node.id}' {key} must be a string path; got {type(value).__name__}",
                )
            path_checked = True
            try:
                resolved = (
                    resolve_data_path(value, data_dir_text)
                    if mcp_root_authority is not None
                    else resolve_sink_data_path(value, data_dir_text, session_id=session_id)
                )
            except (OSError, TypeError, ValueError):
                return _path_value_failure(
                    component_id=node.id,
                    component_type="transform",
                    option_name=key,
                    mcp_root_authority=mcp_root_authority,
                    detail=f"{node.node_type.capitalize()} '{node.id}' {key} is not a valid path",
                )
            if not any(resolved.is_relative_to(directory) for directory in allowed_sink_dirs):
                return PhaseFailure(
                    passed_checks=(),
                    failed_check=ValidationCheck(
                        name=CHECK_PATH_ALLOWLIST,
                        passed=False,
                        detail=f"{node.node_type.capitalize()} '{node.id}' {key} '{value}' is outside allowed output directories",
                        affected_nodes=(),
                        outcome_code=None,
                    ),
                    errors=(
                        ValidationError(
                            component_id=node.id,
                            component_type="transform",
                            message=f"Path traversal blocked: {node.node_type} '{node.id}' {key}='{value}' resolves outside allowed directories",
                            suggestion="Use a path within the configured data root."
                            if mcp_root_authority is not None
                            else "Use a path within this session's output or blob subtree.",
                            error_code=None,
                        ),
                    ),
                    readiness=_blocked_readiness(
                        code="path_allowlist",
                        detail=f"{node.node_type} {node.id} {key} resolves outside allowed output directories",
                        component_id=node.id,
                        component_type="transform",
                    ),
                )

    detail = "All paths within allowed directories" if path_checked else "No path option — check skipped"
    return PhaseReport(
        artifact=policy,
        checks=(ValidationCheck(name=CHECK_PATH_ALLOWLIST, passed=True, detail=detail, affected_nodes=(), outcome_code=None),),
    )


@observation_boundary(
    tier=3,
    source="composer-authored web fetch network options",
    source_param="policy",
    suppresses=("R5",),
    invariant="returns typed policy evidence or a typed validation failure for every disallowed network shape",
)
def validate_web_network_policy(
    policy: PolicyLoweredState,
    *,
    plugin_snapshot: PluginAvailabilitySnapshot,
) -> PhaseReport[PolicyLoweredState] | PhaseFailure:
    """Reject web-authored private-network fetch configuration."""
    errors: list[ValidationError] = []
    fetch_transform_names = http_fetch_transform_names()
    for node in policy.state.nodes:
        if plugin_snapshot.is_trained_operator or node.plugin not in fetch_transform_names:
            continue
        http_options = node.options["http"] if "http" in node.options else None
        if not isinstance(http_options, Mapping) or "allowed_hosts" not in http_options:
            continue
        allowed_hosts = http_options["allowed_hosts"]
        if allowed_hosts == "allow_private":
            message = (
                f"{node.plugin}.http.allowed_hosts='allow_private' is not permitted in web execution. "
                "Web-authored pipelines may only use public SSRF policy; private-network fetching requires "
                "an operator-owned runtime outside the web composer."
            )
        elif isinstance(allowed_hosts, Sequence) and not isinstance(allowed_hosts, str):
            message = (
                f"{node.plugin}.http.allowed_hosts CIDR allowlists are not permitted in web execution. "
                "Web-authored pipelines may only use allowed_hosts='public_only'; private-network fetching "
                "requires an operator-owned runtime outside the web composer."
            )
        else:
            continue
        error_code = "web_scrape_private_network_not_allowed" if node.plugin == "web_scrape" else "web_fetch_private_network_not_allowed"
        errors.append(
            ValidationError(
                component_id=node.id,
                component_type="transform",
                message=message,
                suggestion=f"Set {node.plugin}.http.allowed_hosts to 'public_only' or remove the option.",
                error_code=error_code,
            )
        )
    if errors:
        return PhaseFailure(
            passed_checks=(),
            failed_check=ValidationCheck(
                name=CHECK_WEB_SCRAPE_NETWORK_POLICY,
                passed=False,
                detail="web fetch transform private-network allowlists are not permitted in web execution",
                affected_nodes=tuple(error.component_id for error in errors if error.component_id is not None),
                outcome_code=None,
            ),
            errors=tuple(errors),
            readiness=_blocked_readiness(
                code="web_scrape_network_policy",
                detail="web fetch transform private-network allowlists are not permitted in web execution.",
                component_id=errors[0].component_id,
                component_type="transform",
            ),
        )
    detail = (
        "Local trained-operator validation is exempt from the web fetch private-network policy"
        if plugin_snapshot.is_trained_operator
        else "No web fetch transform private-network allowlists found"
    )
    return PhaseReport(
        artifact=policy,
        checks=(ValidationCheck(name=CHECK_WEB_SCRAPE_NETWORK_POLICY, passed=True, detail=detail, affected_nodes=(), outcome_code=None),),
    )


@observation_boundary(
    tier=3,
    source="composer-authored web fetch resource options",
    source_param="policy",
    suppresses=("R5",),
    invariant="returns typed policy evidence or explicit typed conversion errors for malformed resource limits",
)
def validate_web_resource_policy(
    policy: PolicyLoweredState,
    *,
    plugin_snapshot: PluginAvailabilitySnapshot,
) -> PhaseReport[PolicyLoweredState] | PhaseFailure:
    """Bound direct HTTP-fetch resource use for web-authored pipelines."""
    errors: list[ValidationError] = []
    fetch_transform_names = http_fetch_transform_names()
    if not plugin_snapshot.is_trained_operator:
        for node in policy.state.nodes:
            if node.plugin not in fetch_transform_names or "http" not in node.options:
                continue
            http_options = node.options["http"]
            if not isinstance(http_options, Mapping):
                errors.append(
                    ValidationError(
                        component_id=node.id,
                        component_type="transform",
                        message=f"{node.plugin}.http must be a mapping; got {type(http_options).__name__}.",
                        suggestion=f"Set {node.plugin}.http to a mapping of HTTP resource options.",
                        error_code="web_fetch_resource_config_invalid",
                    )
                )
                continue
            if "timeout" in http_options:
                raw_timeout = http_options["timeout"]
                parsed_timeout = _parse_resource_limit(
                    raw_timeout,
                    component_id=node.id,
                    plugin_name=node.plugin,
                    option_name="timeout",
                    maximum=_WEB_HTTP_FETCH_MAX_TIMEOUT_SECONDS,
                )
                if parsed_timeout.error is not None:
                    errors.append(parsed_timeout.error)
                elif parsed_timeout.value is not None and parsed_timeout.value > _WEB_HTTP_FETCH_MAX_TIMEOUT_SECONDS:
                    errors.append(
                        ValidationError(
                            component_id=node.id,
                            component_type="transform",
                            message=(
                                f"{node.plugin}.http.timeout={parsed_timeout.value} exceeds the web execution limit of "
                                f"{_WEB_HTTP_FETCH_MAX_TIMEOUT_SECONDS} seconds."
                            ),
                            suggestion=f"Set {node.plugin}.http.timeout to {_WEB_HTTP_FETCH_MAX_TIMEOUT_SECONDS} or less.",
                            error_code="web_fetch_resource_limit_exceeded",
                        )
                    )
            response_limits = []
            if node.plugin == "web_scrape":
                from elspeth.plugins.transforms.web_scrape import WebScrapeHTTPConfig

                # An omitted or null decoded limit inherits max_body_bytes, checked once below.
                # The client bounds accumulation before checking the decompression ratio.
                for option in ("max_body_bytes", "max_decoded_body_bytes", "max_encoded_body_bytes"):
                    raw = http_options[option] if option in http_options else WebScrapeHTTPConfig.model_fields[option].default
                    if option != "max_decoded_body_bytes" or raw is not None:
                        response_limits.append((option, raw))
            elif "max_body_bytes" in http_options:
                response_limits.append(("max_body_bytes", http_options["max_body_bytes"]))
            for option, raw in response_limits:
                parsed = _parse_resource_limit(
                    raw,
                    component_id=node.id,
                    plugin_name=node.plugin,
                    option_name=option,
                    maximum=_WEB_HTTP_FETCH_MAX_BODY_BYTES,
                )
                if parsed.error is not None:
                    errors.append(parsed.error)
                elif parsed.value is not None and parsed.value > _WEB_HTTP_FETCH_MAX_BODY_BYTES:
                    errors.append(
                        ValidationError(
                            component_id=node.id,
                            component_type="transform",
                            message=(
                                f"{node.plugin}.http.{option}={parsed.value} exceeds the web execution limit of "
                                f"{_WEB_HTTP_FETCH_MAX_BODY_BYTES} bytes."
                            ),
                            suggestion=f"Set {node.plugin}.http.{option} to {_WEB_HTTP_FETCH_MAX_BODY_BYTES} or less.",
                            error_code="web_fetch_resource_limit_exceeded",
                        )
                    )
            if "max_request_body_bytes" in http_options:
                raw_max_request_body_bytes = http_options["max_request_body_bytes"]
                parsed_max_request_body_bytes = _parse_resource_limit(
                    raw_max_request_body_bytes,
                    component_id=node.id,
                    plugin_name=node.plugin,
                    option_name="max_request_body_bytes",
                    maximum=_WEB_HTTP_FETCH_MAX_REQUEST_BODY_BYTES,
                )
                if parsed_max_request_body_bytes.error is not None:
                    errors.append(parsed_max_request_body_bytes.error)
                elif (
                    parsed_max_request_body_bytes.value is not None
                    and parsed_max_request_body_bytes.value > _WEB_HTTP_FETCH_MAX_REQUEST_BODY_BYTES
                ):
                    errors.append(
                        ValidationError(
                            component_id=node.id,
                            component_type="transform",
                            message=(
                                f"{node.plugin}.http.max_request_body_bytes={parsed_max_request_body_bytes.value} "
                                f"exceeds the web execution limit of {_WEB_HTTP_FETCH_MAX_REQUEST_BODY_BYTES} bytes."
                            ),
                            suggestion=(
                                f"Set {node.plugin}.http.max_request_body_bytes to {_WEB_HTTP_FETCH_MAX_REQUEST_BODY_BYTES} or less."
                            ),
                            error_code="web_fetch_resource_limit_exceeded",
                        )
                    )
    if errors:
        return PhaseFailure(
            passed_checks=(),
            failed_check=ValidationCheck(
                name=CHECK_WEB_FETCH_RESOURCE_POLICY,
                passed=False,
                detail="HTTP-fetch resource configuration violates the web execution policy",
                affected_nodes=tuple(error.component_id for error in errors if error.component_id is not None),
                outcome_code=None,
            ),
            errors=tuple(errors),
            readiness=_blocked_readiness(
                code=CHECK_WEB_FETCH_RESOURCE_POLICY,
                detail="HTTP-fetch resource configuration violates the web execution policy.",
                component_id=errors[0].component_id,
                component_type="transform",
            ),
        )
    detail = (
        "Local trained-operator validation is exempt from the web HTTP-fetch resource policy"
        if plugin_snapshot.is_trained_operator
        else "No HTTP-fetch resource limits exceed the web execution policy"
    )
    return PhaseReport(
        artifact=policy,
        checks=(ValidationCheck(name=CHECK_WEB_FETCH_RESOURCE_POLICY, passed=True, detail=detail, affected_nodes=(), outcome_code=None),),
    )


@observation_boundary(
    tier=3,
    source="composer-authored nested plugin options and secret markers",
    source_param="obj",
    suppresses=("R5",),
    invariant="returns only normalized secret names/scopes and ignores non-marker leaves",
)
def _collect_secret_refs(obj: object, env_ref_names: set[str] | frozenset[str] | None = None) -> list[tuple[str, SecretScope | None]]:
    """Collect deferred-secret names together with their requested scope."""
    refs: list[tuple[str, SecretScope | None]] = []
    if isinstance(obj, Mapping):
        marker = parse_secret_ref_marker(obj)
        if marker is not None:
            refs.append(marker)
            return refs
        for value in obj.values():
            refs.extend(_collect_secret_refs(value, env_ref_names))
    elif isinstance(obj, (list, tuple)):
        for item in obj:
            refs.extend(_collect_secret_refs(item, env_ref_names))
    else:
        ref = secret_env_ref_name(obj, env_ref_names or frozenset())
        if ref is not None:
            refs.append((ref, None))
    return refs


def _secret_ref_exists(
    secret_service: WebSecretResolver,
    user_id: str,
    secret_ref: tuple[str, SecretScope | None],
) -> bool:
    name, scope = secret_ref
    if scope is None:
        return secret_service.has_ref(user_id, name)
    # Adjudication candidate: nominal admission of an owned dependency; the
    # runtime-checkable Protocol is intentionally not an authority check.
    if not isinstance(secret_service, ScopedSecretResolver):
        raise TypeError("Scoped secret validation requires the owned ScopedSecretResolver.has_ref_scoped dependency")
    return secret_service.has_ref_scoped(user_id, name, scope)


SECRET_REF_OUTSIDE_CREDENTIAL_OPTION = "secret_ref_outside_credential_option"
SECRET_REF_UNACCOUNTED = "secret_ref_unaccounted"
SECRET_REF_UNADDRESSABLE = "secret_ref_unaddressable"


def _secret_site_refusal_error(refusal: SecretSiteRefusal) -> ValidationError:
    """One admission refusal as a ledger error: names and positions, never values."""
    if refusal.kind == "outside_options":
        return ValidationError(
            component_id=refusal.component_id,
            component_type=refusal.component_type,
            message=(
                f"{refusal.component_type} '{refusal.component_id}' field '{refusal.field_path}' holds a reference to "
                f"secret '{refusal.secret_name}'. A secret can be wired only into a plugin's credential option; "
                "a reference anywhere else is plain text and is never resolved."
            ),
            suggestion=(
                "Remove the secret reference from this field. To give the plugin the secret, use wire_secret_ref on "
                "one of its credential fields."
            ),
            error_code=SECRET_REF_OUTSIDE_CREDENTIAL_OPTION,
        )
    if refusal.kind == "unaddressable":
        return ValidationError(
            component_id=refusal.component_id,
            component_type=refusal.component_type,
            message=(
                f"{refusal.component_type} '{refusal.component_id}' option '{refusal.field_path}' holds a reference to "
                f"secret '{refusal.secret_name}' at a position no wiring rule can name: the whole options value, or "
                "under a key that is not text, contains a dot, or is spelled like a list position such as [0]. The "
                "secret cannot be wired there."
            ),
            suggestion=(
                "Move the reference to a credential option whose path uses only text keys with no dot and no "
                "list-position spelling: use wire_secret_ref for a top-level option, or write the "
                f'{{"secret_ref": "{refusal.secret_name}"}} marker inline in the options for a nested one.'
            ),
            error_code=SECRET_REF_UNADDRESSABLE,
        )
    return ValidationError(
        component_id=refusal.component_id,
        component_type=refusal.component_type,
        message=(
            f"{refusal.component_type} '{refusal.component_id}' option '{refusal.field_path}' holds a reference to secret "
            f"'{refusal.secret_name}' that the pipeline's author did not write there and the operator profile did not bind."
        ),
        suggestion="Re-select the operator profile, or remove the secret reference and wire the secret again.",
        error_code=SECRET_REF_UNACCOUNTED,
    )


def _secret_evidence_without_service(policy: PolicyLoweredState, sites: AdmittedSecretSites | None) -> PhaseReport[SecretValidatedState]:
    return PhaseReport(
        artifact=SecretValidatedState(policy=policy, all_secret_refs=(), admitted_secret_sites=sites),
        checks=(
            ValidationCheck(
                name=CHECK_SECRET_REFS,
                passed=True,
                detail="No secret service — check skipped",
                affected_nodes=(),
                outcome_code=CHECK_OUTCOME_SECRET_REFS_SKIPPED_NO_SERVICE,
            ),
        ),
    )


def validate_secret_evidence(
    policy: PolicyLoweredState,
    *,
    secret_service: WebSecretResolver | None,
    user_id: str | None,
    secret_wiring_policy: SecretWiringPolicy | None = None,
) -> PhaseReport[SecretValidatedState] | PhaseFailure:
    """Validate secret markers and retain the evidence needed for loading.

    Beyond existence / fabrication / placement, every wired secret use is
    authorization-checked against the server-authored destination allowlist
    (``secret_wiring_policy``, elspeth-f3c1aafd25) — deny-by-default, so a
    marker introduced past ``wire_secret_ref`` (patch tools, ``set_pipeline``,
    YAML paste) is still refused here before any resolution. The
    authorization walk runs over ``policy.authored_state``, NOT the lowered
    state: operator-profile lowering injects credential markers server-side
    from the deployment's own ``llm_profiles`` settings, and those are
    server-authored end-to-end — only markers the composer/user authored
    need destination authorization.
    """
    state = policy.state
    all_refs: list[tuple[str, SecretScope | None]] = []
    fabricated_components: list[tuple[str | None, str | None, list[str]]] = []

    if secret_service is not None and user_id is not None:
        env_ref_names = frozenset(item.name for item in secret_service.list_refs(user_id))
    else:
        env_ref_names = deferred_secret_names()
        if not env_ref_names and secret_wiring_policy is None:
            return _secret_evidence_without_service(policy, None)

    # Placement is judged on the lowered state; authorization on the
    # AUTHORED state only — see the docstring: profile-lowered credential
    # markers are server-authored and exempt, reported by the lowering
    # seam rather than inferred. Both, and the admitted sites, come from
    # the one admission function the frozen-settings sites also call.
    admission = admit_secret_sites(
        authored=policy.authored_state,
        lowered=state,
        operator_profile_references=policy.operator_profile_secret_references,
        inventory_names=env_ref_names,
        secret_wiring_policy=secret_wiring_policy,
    )
    without_service = secret_service is None or user_id is None
    if without_service:
        credentialless = unauthorized_wirings_without_service(admission, secret_wiring_policy)
        if not credentialless:
            return _secret_evidence_without_service(policy, None if admission.refused else admission.sites)
        admission = SecretSiteAdmission(sites=admission.sites, disallowed=(), unauthorized=credentialless, refusals=())

    for source_name, source in state.sources.items():
        source_component = _source_policy_component_id(source_name)
        all_refs.extend(_collect_secret_refs(source.options, env_ref_names))
        fabricated = collect_credential_field_violations(source.options, env_ref_names)
        if fabricated:
            fabricated_components.append((source_component, "source", fabricated))
    for node in state.nodes:
        all_refs.extend(_collect_secret_refs(node.options, env_ref_names))
        from elspeth.web.credential_guard import field_mapper_credential_options_projection

        fabricated = collect_credential_field_violations(
            field_mapper_credential_options_projection(node.options)
            if node.node_type == "transform" and node.plugin == "field_mapper"
            else node.options,
            env_ref_names,
        )
        if fabricated:
            fabricated_components.append((node.id, "transform", fabricated))
    for output in state.outputs:
        all_refs.extend(_collect_secret_refs(output.options, env_ref_names))
        fabricated = collect_credential_field_violations(output.options, env_ref_names)
        if fabricated:
            fabricated_components.append((output.name, "sink", fabricated))
    if without_service:
        all_refs.clear()
        fabricated_components.clear()

    disallowed_components = [(item.component_id, item.component_type, item.plugin, list(item.violations)) for item in admission.disallowed]
    unauthorized_components: list[tuple[str | None, str, str, list[tuple[str | None, str, str]]]] = []
    for item in admission.unauthorized:
        if unauthorized_components and unauthorized_components[-1][:3] == (item.component_id, item.component_type, item.plugin):
            unauthorized_components[-1][3].append((item.secret_name, item.field_path, item.denial))
        else:
            unauthorized_components.append(
                (item.component_id, item.component_type, item.plugin, [(item.secret_name, item.field_path, item.denial)])
            )

    missing_refs = (
        []
        if secret_service is None or user_id is None
        else [ref[0] for ref in all_refs if not _secret_ref_exists(secret_service, user_id, ref)]
    )
    if missing_refs or fabricated_components or admission.refused:
        detail_parts: list[str] = []
        errors: list[ValidationError] = []
        if missing_refs:
            names = ", ".join(missing_refs)
            detail_parts.append(f"Missing secret references: {names}")
            errors.append(
                ValidationError(
                    component_id=None,
                    component_type=None,
                    message=f"Cannot resolve secret references: {names}",
                    suggestion="Add the missing secrets via the Secrets panel before executing.",
                    error_code="missing_secret_ref",
                )
            )
        if fabricated_components:
            fabricated_summary = ", ".join(f"{component_id}:{','.join(fields)}" for component_id, _type, fields in fabricated_components)
            detail_parts.append("Literal value in credential field(s): " + fabricated_summary)
            for component_id, component_type, fields in fabricated_components:
                fields_text = ", ".join(fields)
                errors.append(
                    ValidationError(
                        component_id=component_id,
                        component_type=component_type,
                        message=f"Credential field(s) {fields_text} contain a literal value; expected a wired secret reference.",
                        suggestion=(
                            "Wire each credential field through the Secrets panel "
                            "(produces a {secret_ref: NAME} marker) instead of typing "
                            "the value directly."
                        ),
                        error_code="fabricated_secret",
                    )
                )
        for component_id, component_type, plugin_name, violations in disallowed_components:
            violation_text = ", ".join(f"{violation.field_path} -> {violation.secret_name}" for violation in violations)
            allowed_text = allowed_secret_ref_fields_text(component_type, plugin_name)
            detail_parts.append(f"Disallowed secret_ref for {plugin_name} {component_id}: {violation_text}")
            errors.extend(
                ValidationError(
                    component_id=component_id,
                    component_type=component_type,
                    message=(
                        f"Plugin '{plugin_name}' field '{violation.field_path}' contains secret_ref "
                        f"'{violation.secret_name}', but only credential-bearing fields may carry secret_ref "
                        f"markers. Allowed credential-bearing fields for this plugin: {allowed_text}."
                    ),
                    suggestion=(
                        "Move the secret_ref marker to an actual credential field, or use a literal "
                        "non-secret value for wire-visible identity/configuration fields."
                    ),
                    error_code="disallowed_secret_ref",
                )
                if violation.emitted_reason is None
                else ValidationError(
                    component_id=component_id,
                    component_type=component_type,
                    message=(
                        f"Plugin '{plugin_name}' field '{violation.field_path}' contains secret_ref "
                        f"'{violation.secret_name}' inside an option whose value is written to output "
                        f"({violation.emitted_reason}). A secret reference cannot be placed in such an "
                        "option, whatever its own field name."
                    ),
                    suggestion=(
                        "Remove the secret_ref marker from this option and use a literal non-secret value; "
                        "wire secrets only to the plugin's own credential fields."
                    ),
                    error_code="disallowed_secret_ref",
                )
                for violation in violations
            )
        for component_id, component_type, plugin_name, unauthorized_sites in unauthorized_components:
            site_text = ", ".join(
                field_path if secret_name is None else f"{field_path} -> {secret_name}"
                for secret_name, field_path, _error in unauthorized_sites
            )
            detail_parts.append(f"Unauthorized secret wiring for {plugin_name} {component_id}: {site_text}")
            errors.extend(
                ValidationError(
                    component_id=component_id,
                    component_type=component_type,
                    message=denial,
                    suggestion=(
                        "Secret wiring is deny-by-default. Ask the deployment operator to add this exact destination "
                        "to secret_wiring_allowlist, or remove the unauthorized authentication configuration."
                    ),
                    error_code="unauthorized_secret_ref",
                )
                for _secret_name, _field_path, denial in unauthorized_sites
            )
        for refusal in admission.refusals:
            detail_parts.append(f"Secret reference refused for {refusal.component_type} {refusal.component_id}: {refusal.field_path}")
            errors.append(_secret_site_refusal_error(refusal))
        return PhaseFailure(
            passed_checks=(),
            failed_check=ValidationCheck(
                name=CHECK_SECRET_REFS,
                passed=False,
                detail="; ".join(detail_parts),
                affected_nodes=(),
                outcome_code=CHECK_OUTCOME_SECRET_REFS_UNRESOLVED,
            ),
            errors=tuple(errors),
            readiness=_blocked_readiness(code="secret_refs", detail="Secret reference validation failed."),
        )
    outcome_code = CHECK_OUTCOME_SECRET_REFS_RESOLVED if all_refs else CHECK_OUTCOME_SECRET_REFS_NO_REFS
    detail = f"All {len(all_refs)} secret reference(s) resolved" if all_refs else "No secret references found"
    return PhaseReport(
        artifact=SecretValidatedState(
            policy=policy,
            all_secret_refs=tuple(all_refs),
            admitted_secret_sites=admission.sites,
        ),
        checks=(ValidationCheck(name=CHECK_SECRET_REFS, passed=True, detail=detail, affected_nodes=(), outcome_code=outcome_code),),
    )


def _semantic_validation_error(
    entry: ValidationEntry,
    semantic_contracts: tuple[SemanticEdgeContract, ...],
) -> ValidationError:
    """Convert one semantic finding into a ledger error with honest attribution."""
    component_id, component_type = semantic_component_attribution(entry.component)
    return ValidationError(
        component_id=component_id,
        component_type=component_type,
        message=entry.message,
        suggestion=assistance_suggestion_for(entry, semantic_contracts),
        error_code=None,
    )


def validate_semantic_evidence(
    secret: SecretValidatedState,
) -> PhaseReport[AuthoredValidatedState] | PhaseFailure:
    """Validate and serialize authored semantic edge contracts."""
    # Advisory (UNKNOWN + WARN) findings do not block execution: they mark a
    # dimension no producer in the registry can declare, and the runtime's
    # ``on_error`` route already handles a value that turns out wrong. Blocking
    # would make the consumer plugin unwireable while the YAML path — which has
    # no semantic gate at all — runs the same pipeline clean.
    semantic_errors, semantic_warnings, semantic_contracts = validate_semantic_contracts(secret.policy.state)
    responses = tuple(serialize_semantic_contracts(semantic_contracts))
    if semantic_errors:
        return PhaseFailure(
            passed_checks=(),
            failed_check=ValidationCheck(
                name=CHECK_SEMANTIC_CONTRACTS,
                passed=False,
                detail="Semantic contract check failed",
                affected_nodes=(),
                outcome_code=None,
            ),
            # Attribution is derived from the component prefix, never assumed:
            # a semantic consumer is a transform node OR a sink output, and
            # hardcoding "transform" reported every sink violation against a
            # node id that does not exist.
            errors=tuple(_semantic_validation_error(entry, semantic_contracts) for entry in semantic_errors),
            readiness=_blocked_readiness(code="semantic_contracts", detail="Semantic contract check failed."),
            semantic_contracts=responses,
        )
    # An advisory that survives only as an integer in prose is not
    # reconstructable evidence. Name the requirements in the detail and carry
    # the nodes in the structured `affected_nodes` field, so a completed run
    # records WHICH contract went unproven rather than merely how many.
    advisory_nodes = tuple(dict.fromkeys(semantic_affected_component_id(entry.component) for entry in semantic_warnings))
    if not semantic_contracts:
        detail = "No semantic contracts to check"
    elif semantic_warnings:
        advisory_codes = ", ".join(
            sorted(
                {
                    contract.requirement.requirement_code
                    for contract in semantic_contracts
                    if contract.outcome is SemanticOutcome.UNKNOWN and contract.requirement.unknown_policy is not UnknownSemanticPolicy.FAIL
                }
            )
        )
        detail = (
            f"{len(semantic_contracts)} semantic contract(s) checked; "
            f"{len(semantic_warnings)} unproven (advisory): {advisory_codes or 'unspecified'}"
        )
    else:
        detail = f"All {len(semantic_contracts)} semantic contract(s) satisfied"
    return PhaseReport(
        artifact=AuthoredValidatedState.from_secret_evidence(secret, semantic_contracts=responses),
        checks=(
            ValidationCheck(name=CHECK_SEMANTIC_CONTRACTS, passed=True, detail=detail, affected_nodes=advisory_nodes, outcome_code=None),
        ),
    )


def validate_batch_options(
    authored: AuthoredValidatedState,
) -> PhaseReport[AuthoredValidatedState] | PhaseFailure:
    """Validate ADR-013 batch-aware transform authoring options."""
    state = authored.policy.state
    batch_option_errors: list[tuple[str, str]] = []
    for node in state.nodes:
        placement_error = _batch_aware_placement_error(node.id, node.node_type, node.plugin, node.output_mode, node.trigger)
        if placement_error is not None:
            batch_option_errors.append((node.id, placement_error))
        required_error = _batch_aware_required_input_fields_error(node.id, node.plugin, node.options)
        if required_error is not None:
            batch_option_errors.append((node.id, required_error))
    numeric_errors, _numeric_warnings = _batch_distribution_profile_value_field_entries(state.sources, state.nodes)
    batch_option_errors.extend((entry.component.removeprefix("node:"), entry.message) for entry in numeric_errors)
    if batch_option_errors:
        return PhaseFailure(
            passed_checks=(),
            failed_check=ValidationCheck(
                name=CHECK_BATCH_TRANSFORM_OPTIONS,
                passed=False,
                detail="Batch-aware transform option check failed",
                affected_nodes=(),
                outcome_code=None,
            ),
            errors=tuple(
                ValidationError(
                    component_id=node_id,
                    component_type="transform",
                    message=message,
                    suggestion=(
                        "Use node_type='aggregation' for batch-aware plugins; remove required_input_fields from batch-aware transform "
                        "options and use schema.required_fields for batch input validation."
                    ),
                    error_code=None,
                )
                for node_id, message in batch_option_errors
            ),
            readiness=_blocked_readiness(code="batch_transform_options", detail="Batch-aware transform option check failed."),
            semantic_contracts=authored.semantic_contracts,
        )
    return PhaseReport(
        artifact=authored,
        checks=(
            ValidationCheck(
                name=CHECK_BATCH_TRANSFORM_OPTIONS,
                passed=True,
                detail="Batch-aware transform options are compatible with ADR-013",
                affected_nodes=(),
                outcome_code=None,
            ),
        ),
    )


def _format_interpretation_site(site: InterpretationReviewSite) -> str:
    return f"{site.kind.value} review pending for {site.component_type} {site.component_id!r}: {site.user_term}"


def _format_interpretation_sites(sites: Sequence[InterpretationReviewSite]) -> str:
    return ", ".join(_format_interpretation_site(site) for site in sites)


def review_interpretations(
    authored: AuthoredValidatedState,
    *,
    allow_pending_placeholders: bool,
) -> PhaseReport[InterpretationValidatedState] | PhaseFailure:
    """Select the execution-strict or authoring-masked interpretation state."""
    state = authored.policy.state
    materialized_state = (
        materialize_state_for_authoring(state)
        if allow_pending_placeholders
        else materialize_state_for_execution(
            state,
            operator_resolved_model_node_ids=authored.policy.operator_resolved_model_node_ids,
        )
    )
    # Adjudication candidate: this is nominal discrimination of an ELSPETH-owned
    # closed result union, not defensive shape checking at a trust boundary.
    if isinstance(materialized_state, InterpretationReviewPending):
        site_detail = _format_interpretation_sites(materialized_state.sites)
        affected_nodes = tuple(dict.fromkeys(site.component_id for site in materialized_state.sites if site.component_type == "transform"))
        single_site = materialized_state.sites[0] if len(materialized_state.sites) == 1 else None
        return PhaseFailure(
            passed_checks=(),
            failed_check=ValidationCheck(
                name=CHECK_INTERPRETATION_REVIEW,
                passed=False,
                detail=f"Interpretation review is pending for {site_detail}.",
                affected_nodes=affected_nodes,
                outcome_code=None,
            ),
            errors=tuple(
                ValidationError(
                    component_id=site.component_id,
                    component_type=site.component_type,
                    message=_format_interpretation_site(site),
                    suggestion=(
                        "Resolve the pending interpretation review before running. "
                        "If no review card is shown, send a composer message so the pending reviews are surfaced."
                    ),
                    error_code=INTERPRETATION_REVIEW_PENDING_CODE,
                )
                for site in materialized_state.sites
            ),
            readiness=_blocked_readiness(
                code=INTERPRETATION_REVIEW_PENDING_CODE,
                detail=site_detail,
                component_id=single_site.component_id if single_site is not None else None,
                component_type=single_site.component_type if single_site is not None else None,
                authoring_valid=True,
                completion_ready=True,
            ),
            semantic_contracts=authored.semantic_contracts,
        )
    return PhaseReport(
        artifact=InterpretationValidatedState(authored=authored, materialized_state=materialized_state),
        checks=(
            ValidationCheck(
                name=CHECK_INTERPRETATION_REVIEW,
                passed=True,
                detail="No pending interpretation review",
                affected_nodes=(),
                outcome_code=None,
            ),
        ),
    )


__all__ = [
    "SecretValidatedState",
    "_collect_secret_refs",
    "lower_plugin_policy",
    "review_interpretations",
    "validate_batch_options",
    "validate_path_policy",
    "validate_secret_evidence",
    "validate_semantic_evidence",
    "validate_web_network_policy",
    "validate_web_resource_policy",
]
