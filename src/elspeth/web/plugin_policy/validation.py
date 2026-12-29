"""Pure validation and lowering for one frozen plugin-policy snapshot."""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field, replace
from typing import Literal, Protocol, cast

from jsonschema import Draft202012Validator
from jsonschema.exceptions import ValidationError as SchemaValidationError
from jsonschema.validators import extend

from elspeth.contracts.aws_s3 import S3ProfiledAuditIdentities, S3ProfiledAuditIdentity
from elspeth.contracts.aws_textract import TextractProfiledAuditIdentities, TextractProfiledAuditIdentity
from elspeth.contracts.blobs_inline import is_widened_blob_ref
from elspeth.contracts.freeze import deep_thaw, freeze_fields
from elspeth.contracts.plugin_capabilities import ControlMode, ControlRole, WebConfigAuthority
from elspeth.contracts.secrets import OptionSecretReference
from elspeth.contracts.trust_boundary import observation_boundary
from elspeth.core.secrets import collect_option_secret_references
from elspeth.plugins.infrastructure.power_automate import PowerAutomateProtocolError, normalize_allowed_origin
from elspeth.web.catalog.schemas import PluginKind, PluginSchemaInfo
from elspeth.web.composer.error_codes import REQUIRED_CONTROL_MODE_FACT
from elspeth.web.composer.state import CompositionState, NodeSpec, OutputSpec, SourceSpec, ValidationEntry, ValidationSummary
from elspeth.web.interpretation_state import AUTHORING_METADATA_OPTION_KEYS
from elspeth.web.plugin_policy.coverage import (
    ControlCoverageFinding,
    _source_component_id,
    _stable_source_items,
    control_coverage_findings,
    direct_queue_sources_text,
)
from elspeth.web.plugin_policy.models import PluginAvailabilitySnapshot, PluginId, PluginUnavailableReason
from elspeth.web.plugin_policy.profiles import LoweredPluginConfig
from elspeth.web.plugin_policy.protection_routes import authored_protection_route_message, content_protection_shared_outputs
from elspeth.web.provider_config_policy import web_aws_s3_endpoint_url_policy_error


class ProfileValidationCatalog(Protocol):
    """Schema reads needed by pure policy validation; never a dispatch guard."""

    def get_schema(self, plugin_type: PluginKind, name: str) -> PluginSchemaInfo: ...


class ProfileValidationRegistry(Protocol):
    """Pure profile operations shared by live discovery and detached facts."""

    def public_schema(
        self, plugin_id: PluginId, full_schema: PluginSchemaInfo, *, available_aliases: tuple[str, ...]
    ) -> PluginSchemaInfo: ...

    def lower_options(self, plugin_id: PluginId, *, alias: str, safe_options: dict[str, object]) -> LoweredPluginConfig: ...


PolicyValidationStage = Literal[
    "plugin_enablement",
    "operator_profile_options",
    "required_control_availability",
    "required_control_coverage",
]

_PROFILE_LOWERING_METADATA_OPTION_KEYS = AUTHORING_METADATA_OPTION_KEYS | {"approved_prompt_artifact_hash"}


def _validate_profile_option_type(
    validator: Draft202012Validator,
    expected: str | list[str],
    instance: object,
    schema: object,
) -> Iterator[SchemaValidationError]:
    """A pinned inline file provisions a string without revealing its content.

    Only type checking is deferred. Enums, unknown properties and all sibling
    constraints still use the public schema; materialized bytes must later pass
    the complete plugin config validation before execution.
    """
    marker = is_widened_blob_ref(instance)
    expects_string = expected == "string" or (type(expected) is list and "string" in expected)
    if expects_string and marker is not None and marker.mode == "inline_content":
        return
    yield from Draft202012Validator.VALIDATORS["type"](validator, expected, instance, schema)


_ProfileOptionsValidator = cast(Callable[..., type[Draft202012Validator]], extend)(
    Draft202012Validator, {"type": _validate_profile_option_type}
)

# Profiled plugins whose operator binding is a STORAGE location rather than an
# LLM-family provider/model/credential set — their rejection prose must speak
# storage-binding repair language or the planner repair loop cannot converge.
_STORAGE_PROFILED_COMPONENT_KINDS: dict[PluginId, str] = {
    PluginId("source", "aws_s3"): "source",
    PluginId("transform", "aws_textract_document_analysis"): "node",
}


@dataclass(frozen=True, slots=True)
class PluginPolicyFinding:
    stage: PolicyValidationStage
    component_id: str | None
    component_type: str | None
    error_code: str
    message: str
    # Per-finding remediation, set when the producer can diagnose the repair
    # more precisely than the stage-level default (control-coverage diagnoses
    # and the endpoint-specific S3 profile denial). ``None`` falls back to the
    # consumer's stage default suggestion.
    suggestion: str | None = None


@dataclass(frozen=True, slots=True)
class OperatorProfileSecretReference:
    """A secret reference that operator-profile lowering placed in a component's executable options.

    Reported by the lowering seam itself: it is a reference in the lowered
    options that the author's own options did not hold at that path. It is
    server-authored, so it needs no wiring authorization, and it is admitted
    at exactly this one position. ``component_name`` is the source name, the
    node id, or the sink name.
    """

    component_type: Literal["source", "transform", "sink"]
    component_name: str
    reference: OptionSecretReference


@dataclass(frozen=True, slots=True)
class PluginPolicyValidationResult:
    executable_state: CompositionState = field(repr=False)
    findings: tuple[PluginPolicyFinding, ...]
    operator_profile_secret_references: tuple[OperatorProfileSecretReference, ...]
    profiled_s3_audit_identities: S3ProfiledAuditIdentities = ()
    profiled_textract_audit_identities: TextractProfiledAuditIdentities = ()

    def findings_for(self, stage: PolicyValidationStage) -> tuple[PluginPolicyFinding, ...]:
        return tuple(finding for finding in self.findings if finding.stage == stage)


@dataclass(frozen=True, slots=True)
class _Component:
    component_id: str
    component_type: Literal["source", "transform", "sink"]
    plugin_id: PluginId | None
    options: Mapping[str, object]
    source_on_validation_failure: str | None

    def __post_init__(self) -> None:
        freeze_fields(self, "options")


def _s3_source_endpoint_override_finding(component: _Component) -> PluginPolicyFinding | None:
    """Keep the endpoint-specific denial ahead of operator-profile lowering."""
    if component.component_type != "source" or component.plugin_id != PluginId("source", "aws_s3"):
        return None
    message = web_aws_s3_endpoint_url_policy_error("aws_s3", component.options)
    if message is None:
        return None
    return PluginPolicyFinding(
        stage="operator_profile_options",
        component_id=component.component_id,
        component_type=component.component_type,
        error_code="aws_s3_endpoint_url_not_allowed",
        message=message,
        suggestion="Remove endpoint_url and use operator-controlled AWS configuration.",
    )


def _textract_alias_as_bucket_finding(component: _Component, alias_inventory: frozenset[str]) -> PluginPolicyFinding | None:
    """Name the alias-as-bucket confusion before the generic schema rejection.

    Battery evidence (elspeth-cd0f6a6cd9, run e41d0e6b): a planner asked to use
    an operator profile authored its alias as a literal bucket value. The
    generic "option not authorable" rejection never names the confusion, so
    the repair loop reattempts bucket shapes instead of selecting the profile.
    Aliases are public enum values, so echoing one is value-safe.
    """
    if component.plugin_id != PluginId("transform", "aws_textract_document_analysis") or not alias_inventory:
        return None
    for option_name in ("bucket", "bucket_field"):
        if option_name not in component.options:
            continue
        value = component.options[option_name]
        if type(value) is str and value in alias_inventory:
            return PluginPolicyFinding(
                stage="operator_profile_options",
                component_id=component.component_id,
                component_type=component.component_type,
                error_code="profile_alias_used_as_bucket",
                message=(
                    f"Option '{option_name}' carries the operator profile alias '{value}' as a literal "
                    "document-location value. Profile aliases are not bucket names or row columns."
                ),
                suggestion="Select the alias with the 'profile' option; rows carry relative object keys in key_field.",
            )
    return None


def validate_plugin_policy(
    state: CompositionState,
    *,
    snapshot: PluginAvailabilitySnapshot,
    profile_registry: ProfileValidationRegistry | None,
    catalog: ProfileValidationCatalog,
) -> PluginPolicyValidationResult:
    """Validate identities/controls and lower public profile options in memory.

    The returned state is executable-only. ``state`` remains the audit-safe
    authored value and is never mutated.
    """
    findings: list[PluginPolicyFinding] = []
    components = _components(state)
    unavailable = {item.plugin_id: item.reason for item in snapshot.unavailable}

    for component in components:
        if component.plugin_id is None:
            findings.append(
                PluginPolicyFinding(
                    stage="plugin_enablement",
                    component_id=component.component_id,
                    component_type=component.component_type,
                    error_code="plugin_unavailable",
                    message="The configured plugin identity is invalid or unavailable.",
                )
            )
            continue
        if component.plugin_id in snapshot.available:
            continue
        # An authorized-but-unavailable plugin carries its recorded reason; a
        # plugin the snapshot never declined at all was simply never authorized.
        reason = unavailable[component.plugin_id] if component.plugin_id in unavailable else PluginUnavailableReason.NOT_AUTHORIZED
        findings.append(
            PluginPolicyFinding(
                stage="plugin_enablement",
                component_id=component.component_id,
                component_type=component.component_type,
                error_code=reason.value,
                message=f"Plugin '{component.plugin_id}' is not available for this request.",
            )
        )

    if not snapshot.is_trained_operator:
        findings.extend(
            finding
            for component in components
            if (finding := _power_automate_origin_finding(component, snapshot.power_automate_allowed_origins)) is not None
        )
        findings.extend(finding for component in components if (finding := _s3_source_endpoint_override_finding(component)) is not None)
        alias_inventory = frozenset(alias for _plugin_id, aliases in snapshot.usable_profile_aliases for alias in aliases)
        findings.extend(
            finding for component in components if (finding := _textract_alias_as_bucket_finding(component, alias_inventory)) is not None
        )

    executable_state = state
    operator_profile_secret_references: tuple[OperatorProfileSecretReference, ...] = ()
    profiled_s3_audit_identities: S3ProfiledAuditIdentities = ()
    profiled_textract_audit_identities: TextractProfiledAuditIdentities = ()
    if not findings and not snapshot.is_trained_operator:
        lowering = _lower_profiled_components(
            state,
            snapshot=snapshot,
            profile_registry=profile_registry,
            catalog=catalog,
        )
        executable_state = lowering.state
        operator_profile_secret_references = lowering.operator_profile_secret_references
        profiled_s3_audit_identities = lowering.profiled_s3_audit_identities
        profiled_textract_audit_identities = lowering.profiled_textract_audit_identities
        findings.extend(lowering.findings)

    selected = dict(snapshot.selected)
    required = tuple(capability for capability, mode in snapshot.control_modes if mode is ControlMode.REQUIRED)
    for capability in required:
        selected_plugin = selected[capability] if capability in selected else None
        if selected_plugin is not None and selected_plugin in snapshot.available:
            continue
        findings.append(
            PluginPolicyFinding(
                stage="required_control_availability",
                component_id=None,
                component_type=None,
                error_code="required_control_unavailable",
                message=f"Required control '{capability.value}' has no available implementation.",
            )
        )

    for capability in required:
        for coverage in control_coverage_findings(state, capability):
            findings.append(_control_coverage_finding(coverage))

    return PluginPolicyValidationResult(
        executable_state=executable_state,
        findings=tuple(findings),
        operator_profile_secret_references=operator_profile_secret_references if not findings else (),
        profiled_s3_audit_identities=profiled_s3_audit_identities,
        profiled_textract_audit_identities=profiled_textract_audit_identities,
    )


@observation_boundary(
    tier=3,
    source="web-authored Power Automate allowed_origin option in a component's untrusted options",
    source_param="component",
    suppresses=("R5",),
    invariant="returns a value-free origin denial for missing, malformed or unapproved authored origins; never resolves credentials",
)
def _power_automate_origin_finding(component: _Component, approved_origins: tuple[str, ...]) -> PluginPolicyFinding | None:
    if component.plugin_id not in (PluginId("source", "power_automate"), PluginId("sink", "power_automate")):
        return None
    authored_origin = component.options["allowed_origin"] if "allowed_origin" in component.options else None
    normalized_origin: str | None = None
    if type(authored_origin) is str:
        try:
            normalized_origin = normalize_allowed_origin(authored_origin)
        except PowerAutomateProtocolError:
            normalized_origin = None
    message = "Power Automate requires an operator-approved HTTPS443 destination origin."
    suggestion = "Set allowed_origin to an operator-approved origin and authorize credential wiring separately."
    auth = component.options["auth"] if "auth" in component.options else None
    identity_method = auth["method"] if type(auth) is type(component.options) and "method" in auth else None
    host = normalized_origin.removeprefix("https://").removesuffix(".") if normalized_origin is not None else None
    current_address_required = identity_method in ("managed_identity", "service_principal") and (
        host == "logic.azure.com" or (host is not None and host.endswith(".logic.azure.com"))
    )
    if current_address_required:
        message = "This address is the old form; copy the current address of the flow from its trigger in Power Automate and have its host permitted."
        suggestion = message
    elif normalized_origin in approved_origins:
        return None
    return PluginPolicyFinding(
        stage="operator_profile_options",
        component_id=component.component_id,
        component_type=component.component_type,
        error_code="power_automate_origin_not_allowed",
        message=message,
        suggestion=suggestion,
    )


# Per-diagnosis remediation for coverage findings, keyed on the finding's
# ``reason`` — never on the stage. The diagnoses have distinct repairs, and a
# stage-level string cannot be right for all of them: telling
# an input-domination (prompt_shield) author to "set on_error to 'discard'"
# names a repair that cannot address the finding, while the error-route
# conflict has exactly that one authorable repair. Total over
# ``ControlCoverageFinding.reason`` (pinned by test); a KeyError here means a
# new reason was added without deciding its remediation.
_CONTROL_COVERAGE_SUGGESTIONS: dict[str, str] = {
    "input_not_dominated": (
        "Interpose the required control transform upstream of the named node so every "
        "path carrying data into it passes the control first: route the producer (or "
        "source) through the control, then connect the control's output to this node. "
        "Then validate again. If that layout is not possible, say so; " + REQUIRED_CONTROL_MODE_FACT
    ),
    "input_fields_unprovable": (
        "Do not scope a control to a guessed field list. Place a "
        "blocking control after any downstream rewrites and set fields: 'all', or give the "
        "node an explicit options.required_input_fields list naming every field its prompt "
        "reads (the template sees exactly those fields) and then protect those exact fields. "
        "Validate again."
    ),
    "output_not_post_dominated": (
        "Wire the required control transform so it sits on every path that carries the "
        "named node's output before any sink, then validate again. If a conforming "
        "layout is not possible, say so; " + REQUIRED_CONTROL_MODE_FACT
    ),
    "output_error_route_not_post_dominated": (
        "Set the named node's on_error to 'discard' — an on_error route is a separate "
        "write path and no control can sit on it (on_error may only name a sink or "
        "'discard'). Then validate again. If failed rows must be kept in a quarantine "
        "sink, say so; " + REQUIRED_CONTROL_MODE_FACT
    ),
    "output_validation_failure_route_not_post_dominated": (
        "Set the named source's on_validation_failure to 'discard'. The current graph "
        "cannot interpose a required output control on a source validation-failure "
        "route. Then validate again. If failed rows must be kept in a quarantine sink, "
        "say so; " + REQUIRED_CONTROL_MODE_FACT
    ),
}


def _field_set(fields: tuple[str, ...]) -> str:
    """Render a coverage field set for an author-facing message."""
    return f"[{', '.join(fields)}]" if fields else "none provable"


def _control_coverage_finding(coverage: ControlCoverageFinding) -> PluginPolicyFinding:
    """Name unrepairable alternate routes and their one authorable repair.

    The bare "not covered" message told authors nothing about WHY an
    otherwise-correct pipeline was rejected, and the on_error case is the one
    that reads as a contradiction: the planner is taught to route failures to a
    quarantine sink, then a required output control rejects the pipeline for
    doing exactly that. The conflict is real and the rejection is correct — an
    on_error edge writes rows to a sink without passing the control, so it is
    an independent output path.

    The repair to name is ``discard``. A transform's ``on_error`` may name a
    sink, the literal ``discard`` or, on a branch, the ``coalesce`` or
    ``row_union`` that closes it, where the row ends as with ``discard``
    (rule 9 in ``core/dag/builder.py``). ``on_error`` is mandatory
    (``transform_missing_on_error``) — so no control transform can sit on an
    error branch. Do NOT offer interposing the control on the error branch: the
    graph rejects that edge (``transform_on_error_unknown_sink`` at the composer
    surface, ``No producer for connection`` when built), so a planner that
    followed the advice would ping-pong between two rejections.

    The source-side ``on_validation_failure`` route has the same topology
    constraint: it may write directly to a sink, but the current graph cannot
    interpose a control on that route. Preserving failed rows is a real need
    with an operator-owned answer; the only authoring repair under REQUIRED is
    ``discard``. Naming that escape hatch keeps the author from concluding the
    requirement is a bug. See ``docs/reference/configuration.md`` — "Required
    controls and error routing".
    """
    if coverage.reason == "output_error_route_not_post_dominated" and coverage.uncovered_stream is not None:
        message = (
            f"Node '{coverage.component_id}' routes its on_error rows to the "
            f"'{coverage.uncovered_stream}' sink, which is an independent output path: those rows "
            f"are written without passing the required '{coverage.capability.value}' "
            f"{coverage.role.value} control, so this node is not covered. A transform's on_error "
            "may only name a sink or 'discard', so no control can be interposed on an error "
            "branch — set this node's on_error to 'discard'. That drops the failed row's content "
            "(nothing reaches a sink to inspect later) while the audit trail still records its "
            "terminal outcome and content hash. Failed rows cannot be kept in a quarantine sink "
            f"while the '{coverage.capability.value}' control is required; {REQUIRED_CONTROL_MODE_FACT}"
        )
    elif coverage.reason == "output_validation_failure_route_not_post_dominated" and coverage.uncovered_stream is not None:
        message = (
            f"Source '{coverage.component_id}' routes rows that fail schema validation to the "
            f"'{coverage.uncovered_stream}' sink through on_validation_failure. The current "
            "graph cannot interpose a required output control on that independent write path, "
            f"so the source is not covered by the required '{coverage.capability.value}' "
            "output control. Set on_validation_failure to 'discard'. That drops the failed "
            "row's content while the audit trail still records its terminal outcome and "
            "content hash. Failed rows cannot be kept in a quarantine sink while this control "
            f"is required; {REQUIRED_CONTROL_MODE_FACT}"
        )
    elif coverage.reason == "input_fields_unprovable" and not coverage.open_way:
        if coverage.scanned_fields:
            message = (
                f"Node '{coverage.component_id}' has a required '{coverage.capability.value}' "
                f"{coverage.role.value} control upstream, but its own protected field set is not an explicit "
                "declaration, so a control scoped to specific fields cannot be credited: protected fields "
                f"{_field_set(coverage.protected_fields)}, control scans {_field_set(coverage.scanned_fields)}. "
                "The prompt template sees exactly options.required_input_fields; with that list empty ([], the "
                "whole row) or not declared, only fields: 'all' covers it."
            )
        else:
            message = (
                f"Node '{coverage.component_id}' has a required '{coverage.capability.value}' "
                f"{coverage.role.value} control, but its protected field set is not an explicit declaration "
                f"(known fields: {_field_set(coverage.protected_fields)}). The prompt template sees exactly "
                "options.required_input_fields; with that list empty ([], the whole row) or not declared, "
                "a control scoped to specific fields cannot cover it. Place a blocking control after any "
                "downstream rewrites with fields: 'all', or declare required_input_fields as the fields the "
                "prompt reads."
            )
    else:
        component_label = "Source" if coverage.component_type == "source" else "Node"
        message = (
            f"{component_label} '{coverage.component_id}' is not covered by the required "
            f"'{coverage.capability.value}' {coverage.role.value} control."
        )
        if coverage.protected_fields and coverage.scanned_fields:
            message += (
                f" It reads row fields {_field_set(coverage.protected_fields)}, while the nearest "
                f"upstream control scans {_field_set(coverage.scanned_fields)}."
            )
        elif coverage.role is ControlRole.OUTPUT and coverage.protected_fields:
            plain = tuple(field for field in coverage.protected_fields if field not in coverage.copied_fields)
            copies = coverage.copied_fields
            plain_text = f" The control does not scan {_field_set(plain)}." if plain else ""
            copy_text = f" Copies of a protected field count too; scan {_field_set(copies)} as well." if copies else ""
            alternative = "" if plain else ", or write a changed value into a new field"
            message += (
                plain_text
                + copy_text
                + f" Use fields: 'all' there, or add the named fields if they still exist at the control{alternative}."
            )
    message += direct_queue_sources_text(coverage.direct_queue_sources)
    # A way past the control is a matter of wiring, whatever the fields say.
    suggestion = _CONTROL_COVERAGE_SUGGESTIONS["input_not_dominated" if coverage.open_way else coverage.reason]
    if coverage.reason == "input_not_dominated" and coverage.protected_fields and coverage.scanned_fields:
        # Both field sets are populated only when a control provably dominates
        # the input (coverage.py decides that with the credit walk itself), so
        # this rejection is a SCOPE mismatch on correct wiring. The keyed
        # suggestion would send the author to interpose a control that is
        # already interposed — a repair that re-emits the same topology and
        # draws the same rejection.
        suggestion = (
            f"The control already covers every path into this node, so do not move it: it scans "
            f"{_field_set(coverage.scanned_fields)} while the node reads row fields "
            f"{_field_set(coverage.protected_fields)}. Extend the control's 'fields' to include every "
            "field the node reads (or set it to 'all'), or change the node so it only reads fields the "
            "control already scans. Then validate again. If neither is possible, say so; " + REQUIRED_CONTROL_MODE_FACT
        )
    return PluginPolicyFinding(
        stage="required_control_coverage",
        component_id=coverage.component_id,
        component_type=coverage.component_type,
        error_code="required_control_coverage",
        message=message,
        suggestion=suggestion,
    )


def _components(state: CompositionState) -> tuple[_Component, ...]:
    result: list[_Component] = []
    for source_name, source in _stable_source_items(state):
        component_id = _source_component_id(source_name)
        result.append(
            _Component(
                component_id=component_id,
                component_type="source",
                plugin_id=PluginId.for_name("source", source.plugin),
                # SourceSpec.options is a Tier-1/2 owned Mapping (frozen at
                # construction); a corrupted shape must crash in deep_thaw,
                # not be silently replaced with {} — which would erase the
                # authored options and disable every downstream policy check.
                options=deep_thaw(source.options),
                source_on_validation_failure=source.on_validation_failure,
            )
        )
    for node in state.nodes:
        if node.plugin is None:
            continue
        result.append(
            _Component(
                component_id=node.id,
                component_type="transform",
                plugin_id=PluginId.for_name("transform", node.plugin),
                options=deep_thaw(node.options),
                source_on_validation_failure=None,
            )
        )
    for output in state.outputs:
        result.append(
            _Component(
                component_id=output.name,
                component_type="sink",
                plugin_id=PluginId.for_name("sink", output.plugin),
                options=deep_thaw(output.options),
                source_on_validation_failure=None,
            )
        )
    return tuple(result)


@dataclass(frozen=True, slots=True)
class _ProfileLowering:
    state: CompositionState = field(repr=False)
    findings: tuple[PluginPolicyFinding, ...]
    operator_profile_secret_references: tuple[OperatorProfileSecretReference, ...]
    profiled_s3_audit_identities: S3ProfiledAuditIdentities
    profiled_textract_audit_identities: TextractProfiledAuditIdentities


def _profile_injected_secret_references(
    authored_references: tuple[OptionSecretReference, ...], executable_references: tuple[OptionSecretReference, ...]
) -> tuple[OptionSecretReference, ...]:
    """References the lowering placed: in the executable options, but not in the author's options at that path.

    Both arguments are the ``{secret_ref}`` references collected from one
    component's options (no inventory names): an operator profile binds
    credentials as markers, and an exact ``${NAME}`` is judged against the
    principal's inventory, which this seam does not hold.
    """
    authored = {(reference.option_path, reference.secret_name, reference.requested_scope) for reference in authored_references}
    return tuple(
        reference
        for reference in executable_references
        if (reference.option_path, reference.secret_name, reference.requested_scope) not in authored
    )


def _lower_profiled_components(
    state: CompositionState,
    *,
    snapshot: PluginAvailabilitySnapshot,
    profile_registry: ProfileValidationRegistry | None,
    catalog: ProfileValidationCatalog,
) -> _ProfileLowering:
    aliases_by_plugin = dict(snapshot.usable_profile_aliases)
    components = _components(state)
    lowered_options: dict[tuple[str, str], dict[str, object]] = {}
    injected_references: dict[tuple[Literal["source", "transform", "sink"], str], tuple[OptionSecretReference, ...]] = {}
    s3_audit_identities_by_component: dict[str, S3ProfiledAuditIdentity] = {}
    textract_audit_identities_by_component: dict[str, TextractProfiledAuditIdentity] = {}
    findings: list[PluginPolicyFinding] = []
    lowering_registry = profile_registry
    lowering_catalog = catalog
    for component in components:
        profile_context = _profile_lowering_context(
            component,
            aliases_by_plugin=aliases_by_plugin,
            profile_registry=lowering_registry,
            catalog=lowering_catalog,
            findings=findings,
        )
        if profile_context is None:
            continue
        plugin_id, aliases, resolved_public_schema = profile_context
        component_options = {name: deep_thaw(value) for name, value in component.options.items()}
        if component.component_type == "source":
            route = component.source_on_validation_failure
            duplicate_route = component_options["on_validation_failure"] if "on_validation_failure" in component_options else route
            if type(route) is not str or type(duplicate_route) is not str or duplicate_route != route:
                findings.append(
                    PluginPolicyFinding(
                        stage="operator_profile_options",
                        component_id=component.component_id,
                        component_type=component.component_type,
                        error_code="plugin_options_invalid",
                        message=(
                            f"Plugin '{plugin_id}' source routing disagrees with its profile-bound "
                            "on_validation_failure option. Keep one exact source routing value."
                        ),
                    )
                )
                continue
            component_options["on_validation_failure"] = route
        authored_options = {name: value for name, value in component_options.items() if name not in _PROFILE_LOWERING_METADATA_OPTION_KEYS}
        authoring_metadata = {name: value for name, value in component_options.items() if name in _PROFILE_LOWERING_METADATA_OPTION_KEYS}
        alias = authored_options.pop("profile") if "profile" in authored_options else None
        if type(alias) is not str or alias not in aliases:
            findings.append(_profile_unavailable_finding(component, plugin_id, available_aliases=tuple(aliases)))
            continue
        public_schema = resolved_public_schema.json_schema
        public_options = {"profile": alias, **authored_options}
        schema_errors = sorted(
            _ProfileOptionsValidator(public_schema).iter_errors(public_options),
            key=lambda error: tuple(str(part) for part in error.absolute_path),
        )
        if schema_errors:
            # Name the defect value-free (pack pressure-suite run 3, P2): the
            # bare "do not match" message hid WHICH option broke profile
            # authoring — a profile-bound node carrying an operator-private
            # option (e.g. max_capacity_retry_seconds) read as "profile gone"
            # and no planner could repair it. Unexpected option NAMES are
            # author-authored keys; offending VALUES are never echoed.
            allowed_properties = set(public_schema["properties"] or ()) if "properties" in public_schema else set()
            unexpected = sorted(set(public_options) - allowed_properties)
            if unexpected:
                if plugin_id in _STORAGE_PROFILED_COMPONENT_KINDS:
                    storage_component_kind = _STORAGE_PROFILED_COMPONENT_KINDS[plugin_id]
                    detail = (
                        f"option(s) not authorable on a profile-bound {storage_component_kind}: {unexpected}. "
                        "Remove them; the operator profile supplies the private storage binding."
                    )
                else:
                    detail = (
                        f"option(s) not authorable on a profile-bound node: {unexpected}. "
                        "The operator profile supplies provider/model/credential/pacing settings — remove them."
                    )
            else:
                failing = sorted({"/".join(str(part) for part in error.absolute_path) or "<options>" for error in schema_errors})
                detail = f"option(s) failing the public profile schema: {failing}."
            findings.append(
                PluginPolicyFinding(
                    stage="operator_profile_options",
                    component_id=component.component_id,
                    component_type=component.component_type,
                    error_code="plugin_options_invalid",
                    message=f"Plugin '{plugin_id}' options do not match its public operator-profile schema; {detail}",
                )
            )
            continue
        try:
            assert lowering_registry is not None
            lowered = _lower_profile_options(
                lowering_registry,
                plugin_id,
                alias=alias,
                safe_options=authored_options,
            )
        except ValueError as exc:
            # Discriminate the two lowering rejections (pack pressure-suite
            # run 3, P2): collapsing private_profile_option into the
            # availability message told authors the profile was gone when the
            # real defect was an operator-private option in their node — a
            # message no planner can repair from.
            if str(exc) == "private_profile_option":
                if plugin_id in _STORAGE_PROFILED_COMPONENT_KINDS:
                    message = (
                        f"Plugin '{plugin_id}' profile-bound options include operator-private storage settings. "
                        "Remove them; the operator profile supplies the private binding."
                    )
                else:
                    message = (
                        f"Plugin '{plugin_id}' profile-bound options include operator-private option(s) "
                        "(provider/model/credential/pacing settings such as pool_size or "
                        "max_capacity_retry_seconds). Remove them."
                    )
            elif str(exc) == "unsafe_s3_object_key":
                message = (
                    f"Plugin '{plugin_id}' requires a canonical relative object key within the selected operator profile. "
                    "Remove absolute, traversal, empty-segment, trailing-separator, or overlong key forms."
                )
            elif str(exc) == "profile_index_not_admitted":
                # Value-free: neither the authored index nor the profile's pin is echoed.
                message = (
                    f"Plugin '{plugin_id}': Index is not admitted by the selected Azure AI Search profile; "
                    "choose an index the profile lists."
                )
            else:
                message = f"Plugin '{plugin_id}' operator profile is no longer available."
            findings.append(
                PluginPolicyFinding(
                    stage="operator_profile_options",
                    component_id=component.component_id,
                    component_type=component.component_type,
                    error_code=(
                        "plugin_options_invalid"
                        if str(exc) in {"private_profile_option", "unsafe_s3_object_key", "profile_index_not_admitted"}
                        else "plugin_unavailable"
                    ),
                    message=message,
                )
            )
            continue
        executable_options = deep_thaw(lowered.executable_options)
        if component.component_type == "source":
            lowered_route = executable_options.pop("on_validation_failure") if "on_validation_failure" in executable_options else None
            if type(lowered_route) is not str or lowered_route != component.source_on_validation_failure:
                findings.append(
                    PluginPolicyFinding(
                        stage="operator_profile_options",
                        component_id=component.component_id,
                        component_type=component.component_type,
                        error_code="profile_unavailable",
                        message=f"Plugin '{plugin_id}' profile lowering changed source on_validation_failure routing.",
                    )
                )
                continue
        if lowered.profiled_s3_audit_identity is not None:
            if component.component_type != "source" or plugin_id != PluginId("source", "aws_s3"):
                raise TypeError("profile resolver returned an S3 audit identity for a non-S3 source")
            s3_audit_identities_by_component[component.component_id] = lowered.profiled_s3_audit_identity
        if lowered.profiled_textract_audit_identity is not None:
            if component.component_type != "transform" or plugin_id != PluginId("transform", "aws_textract_document_analysis"):
                raise TypeError("profile resolver returned a Textract audit identity for a non-Textract component")
            textract_audit_identities_by_component[component.component_id] = lowered.profiled_textract_audit_identity
        lowered_options[(component.component_type, component.component_id)] = {
            **executable_options,
            **authoring_metadata,
        }
        injected_references[(component.component_type, component.component_id)] = _profile_injected_secret_references(
            tuple(collect_option_secret_references(authored_options)),
            tuple(collect_option_secret_references(executable_options)),
        )

    if findings:
        return _ProfileLowering(state, _normalized_profile_findings(findings), (), (), ())

    sources: dict[str, SourceSpec] = {}
    for source_name, source in state.sources.items():
        source_key = ("source", _source_component_id(source_name))
        sources[source_name] = replace(source, options=lowered_options[source_key]) if source_key in lowered_options else source
    nodes: list[NodeSpec] = []
    for node in state.nodes:
        node_key = ("transform", node.id)
        nodes.append(replace(node, options=lowered_options[node_key]) if node_key in lowered_options else node)
    outputs: list[OutputSpec] = []
    for output in state.outputs:
        output_key = ("sink", output.name)
        outputs.append(replace(output, options=lowered_options[output_key]) if output_key in lowered_options else output)
    profiled_s3_audit_identities = tuple(
        (source_name, s3_audit_identities_by_component[component_id])
        for source_name in sources
        if (component_id := _source_component_id(source_name)) in s3_audit_identities_by_component
    )
    profiled_textract_audit_identities = tuple(
        (node.id, textract_audit_identities_by_component[node.id])
        for node in state.nodes
        if node.id in textract_audit_identities_by_component
    )
    source_names_by_component_id = {_source_component_id(source_name): source_name for source_name in state.sources}
    operator_profile_secret_references = tuple(
        OperatorProfileSecretReference(
            component_type,
            source_names_by_component_id[component_id] if component_type == "source" else component_id,
            reference,
        )
        for (component_type, component_id), references in injected_references.items()
        for reference in references
    )
    return _ProfileLowering(
        replace(state, sources=sources, nodes=tuple(nodes), outputs=tuple(outputs)),
        (),
        operator_profile_secret_references,
        profiled_s3_audit_identities,
        profiled_textract_audit_identities,
    )


def _profile_unavailable_finding(
    component: _Component,
    plugin_id: PluginId,
    available_aliases: tuple[str, ...] = (),
) -> PluginPolicyFinding:
    # Two distinct realities need distinct codes: profiles exist but the
    # options failed to select one (author-fixable — name the aliases), and
    # no profile is configured or available at all (operator-fixable).
    # Conflating them told authors "an operator must enable a profile" while
    # a valid alias was sitting in the enum, causing false honest declines.
    if available_aliases:
        message = (
            f"Plugin '{plugin_id}' requires an operator profile and the options did not select "
            f"one: set the 'profile' option to one of the operator-approved aliases "
            f"{sorted(available_aliases)!r}."
        )
    else:
        message = (
            f"Plugin '{plugin_id}' is installed but not turned on in this deployment: "
            "it requires an operator profile and none is configured or available. "
            "An operator must enable a profile before this plugin can be used."
        )
    return PluginPolicyFinding(
        stage="operator_profile_options",
        component_id=component.component_id,
        component_type=component.component_type,
        error_code="plugin_options_invalid" if available_aliases else "profile_unavailable",
        message=message,
    )


@dataclass(frozen=True, slots=True)
class ProfileAwareValidationResult:
    """One authoritative composer validation result for authored web state."""

    authored_state: CompositionState
    executable_state: CompositionState = field(repr=False)
    policy_findings: tuple[PluginPolicyFinding, ...]
    validation: ValidationSummary


_IMMEDIATE_BLOCKING_STAGES: frozenset[PolicyValidationStage] = frozenset({"plugin_enablement", "operator_profile_options"})


def validate_authored_composition_state(
    state: CompositionState,
    *,
    snapshot: PluginAvailabilitySnapshot,
    profile_registry: ProfileValidationRegistry | None,
    catalog: ProfileValidationCatalog,
) -> ProfileAwareValidationResult:
    """Validate authored state once through the principal's policy boundary."""
    protection_entries = tuple(
        ValidationEntry(
            component=f"node:{finding.node_name}",
            message=authored_protection_route_message(finding, snapshot),
            severity="high",
            error_code="content_protection_error_route_shares_output",
        )
        for finding in content_protection_shared_outputs(state, snapshot=snapshot, catalog=catalog)
    )
    if snapshot.is_trained_operator:
        validation = state.validate()
        if protection_entries:
            validation = replace(
                validation,
                is_valid=False,
                errors=(*protection_entries, *validation.errors),
            )
        return ProfileAwareValidationResult(
            authored_state=state,
            executable_state=state,
            policy_findings=(),
            validation=validation,
        )

    policy = validate_plugin_policy(
        state,
        snapshot=snapshot,
        profile_registry=profile_registry,
        catalog=catalog,
    )
    blocking = tuple(finding for finding in policy.findings if finding.stage in _IMMEDIATE_BLOCKING_STAGES)
    evidence = tuple(finding for finding in policy.findings if finding.stage not in _IMMEDIATE_BLOCKING_STAGES)
    blocking_entries = tuple(_validation_entry(finding, severity="high") for finding in blocking)
    evidence_entries = tuple(_validation_entry(finding, severity="medium") for finding in evidence)

    if blocking_entries:
        summary = ValidationSummary(
            is_valid=False,
            errors=(*protection_entries, *blocking_entries),
            warnings=evidence_entries,
        )
    else:
        executable_summary = policy.executable_state.validate()
        summary = replace(
            executable_summary,
            is_valid=not protection_entries and executable_summary.is_valid,
            errors=(*protection_entries, *executable_summary.errors),
            warnings=(*evidence_entries, *executable_summary.warnings),
        )

    return ProfileAwareValidationResult(
        authored_state=state,
        executable_state=policy.executable_state,
        policy_findings=policy.findings,
        validation=summary,
    )


def _validation_entry(finding: PluginPolicyFinding, *, severity: Literal["high", "medium"]) -> ValidationEntry:
    component = "pipeline"
    if finding.component_id is not None:
        if finding.component_type == "transform":
            component = f"node:{finding.component_id}"
        elif finding.component_type == "sink":
            component = f"output:{finding.component_id}"
        else:
            component = finding.component_id
    return ValidationEntry(
        component=component,
        message=finding.message,
        severity=severity,
        error_code=finding.error_code,
    )


def _profile_lowering_context(
    component: _Component,
    *,
    aliases_by_plugin: Mapping[PluginId, tuple[str, ...]],
    profile_registry: ProfileValidationRegistry | None,
    catalog: ProfileValidationCatalog,
    findings: list[PluginPolicyFinding],
) -> tuple[PluginId, tuple[str, ...], PluginSchemaInfo] | None:
    """Resolve the public profile schema or record one closed failure."""
    plugin_id = component.plugin_id
    if plugin_id is None:
        return None
    full_schema = catalog.get_schema(plugin_id.kind, plugin_id.name)
    requires_profile = full_schema.web_config_authority is WebConfigAuthority.OPERATOR_PROFILED
    if not requires_profile and "profile" not in component.options:
        return None
    aliases = aliases_by_plugin[plugin_id] if plugin_id in aliases_by_plugin else ()
    if not requires_profile and not aliases:
        findings.append(
            PluginPolicyFinding(
                stage="operator_profile_options",
                component_id=component.component_id,
                component_type=component.component_type,
                error_code="plugin_options_invalid",
                message=f"Plugin '{plugin_id}' does not offer operator profiles for this request; remove the profile option and use its authored options.",
            )
        )
        return None
    if profile_registry is None or not aliases:
        findings.append(_profile_unavailable_finding(component, plugin_id))
        return None
    public_schema = profile_registry.public_schema(
        plugin_id,
        full_schema,
        available_aliases=aliases,
    )
    return plugin_id, aliases, public_schema


def _normalized_profile_findings(findings: list[PluginPolicyFinding]) -> tuple[PluginPolicyFinding, ...]:
    """Normalize unavailable bindings without relabelling author option errors."""
    return tuple(
        replace(finding, error_code="profile_unavailable")
        if finding.stage == "operator_profile_options" and finding.error_code == "plugin_unavailable"
        else finding
        for finding in findings
    )


def _lower_profile_options(
    profile_registry: ProfileValidationRegistry,
    plugin_id: PluginId,
    *,
    alias: str,
    safe_options: dict[str, object],
) -> LoweredPluginConfig:
    """Collapse expected resolver outages into the established ValueError path."""
    try:
        return profile_registry.lower_options(plugin_id, alias=alias, safe_options=safe_options)
    except RuntimeError as exc:
        raise ValueError("profile_unavailable") from exc
