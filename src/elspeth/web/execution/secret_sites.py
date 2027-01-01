"""Secret-site admission: the exact document positions a pipeline may resolve secrets at.

One function, ``admit_secret_sites``, decides admission for the secret
evidence gate and for both places that freeze a run's settings (approval
binding and execute). It judges a pair of states: the state the author wrote
(``authored``) and the state plugin-policy lowering produced from it
(``lowered``), the one the runtime document is generated from. A reference is
admitted at one position only when every verdict agrees:

- placement: the lowered option may carry a secret (a credential field, not an
  option written to output);
- authorization: the author's reference matches the server-authored wiring
  allowlist, or operator-profile lowering itself placed it (reported by the
  lowering seam, which compares each profiled component's options before and
  after lowering; never inferred from the runtime document);
- accounting: every reference in the lowered options is either the author's,
  at the same path with the same name, scope and form, or the seam's;
- emission: lowering writes that option into the runtime document. An option
  lowering does not emit is not a site; there is nothing there to resolve.

A reference anywhere outside a component's options (a gate condition, a
route, a source's routing, an edge label, metadata) is refused outright.

The runtime document is never searched for references: the resolver visits
only the positions returned here, and fails closed if one does not hold the
reference it was admitted with.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass
from functools import partial
from typing import Literal

from elspeth.contracts.secrets import (
    AdmittedSecretSite,
    AdmittedSecretSites,
    DocumentPathSegment,
    NamedListEntry,
    OptionSecretReference,
    SecretRefPlacementViolation,
    WebSecretResolver,
)
from elspeth.core.dag.wiring import WiredTransform
from elspeth.core.secrets import collect_disallowed_secret_ref_markers, collect_option_secret_references
from elspeth.plugins.infrastructure.azure_auth import azure_blob_managed_identity_requested
from elspeth.web.composer.state import CompositionState, NodeSpec, OutputSpec, SourceSpec
from elspeth.web.composer.yaml_generator import (
    node_option_document_path,
    output_option_document_path,
    source_option_document_path,
)
from elspeth.web.execution._validation_materialization import _source_policy_component_id
from elspeth.web.plugin_policy.validation import OperatorProfileSecretReference
from elspeth.web.secrets.ref_policy import allowed_secret_ref_fields, emitted_option_values_for_secret_placement
from elspeth.web.secrets.wiring_policy import SecretWiringPolicy, secret_wiring_authorization_error

SecretSiteRefusalKind = Literal["unaccounted", "unaddressable", "outside_options"]

_Locator = Callable[[tuple[str | int, ...]], tuple[DocumentPathSegment, ...] | None]


def bind_model_wait_entries(transforms: Sequence[WiredTransform], admitted: AdmittedSecretSites) -> None:
    """Bind only the admitted credential name, once per step before execution."""
    from elspeth.contracts import TransformProtocol
    from elspeth.plugins.transforms.llm.transform import LLMTransform

    entries = {site.document_path: site.secret_name for site in admitted.sites}
    for wired in transforms:
        plugin: TransformProtocol | LLMTransform = wired.plugin
        if isinstance(plugin, LLMTransform):
            path = ("transforms", NamedListEntry(wired.settings.name), "options")
            plugin.key_entry = entries.get((*path, "api_key")) or entries.get((*path, "aws_secret_access_key"))


@dataclass(frozen=True, slots=True)
class DisallowedSecretPlacement:
    """Lowered options that carry a secret reference where no secret may go."""

    component_id: str | None
    component_type: str
    plugin: str
    violations: tuple[SecretRefPlacementViolation, ...]


@dataclass(frozen=True, slots=True)
class UnauthorizedSecretWiring:
    """One authored reference the server-authored wiring allowlist does not authorize."""

    component_id: str | None
    component_type: str
    plugin: str
    secret_name: str | None
    field_path: str
    denial: str


@dataclass(frozen=True, slots=True)
class SecretSiteRefusal:
    """A reference admission refuses: names and positions only, never values.

    ``outside_options``: the reference sits outside every component's options.
    ``unaccounted``: the lowered options hold a reference that is neither the
    author's nor placed by operator-profile lowering. ``unaddressable``: the
    reference sits where the wiring rules cannot name it: under a key that is
    not text, contains a dot or is spelled like a list position ``[N]``, or in
    place of the whole options value.
    """

    kind: SecretSiteRefusalKind
    component_id: str
    component_type: str
    field_path: str
    secret_name: str


@dataclass(frozen=True, slots=True)
class SecretSiteAdmission:
    """The admitted sites, and every refusal; admission holds only when there are no refusals."""

    sites: AdmittedSecretSites
    disallowed: tuple[DisallowedSecretPlacement, ...]
    unauthorized: tuple[UnauthorizedSecretWiring, ...]
    refusals: tuple[SecretSiteRefusal, ...]

    @property
    def refused(self) -> bool:
        return bool(self.disallowed or self.unauthorized or self.refusals)


class SecretSiteAdmissionDiverged(RuntimeError):
    """A frozen run's states are refused by the admission its preflight passed.

    Raised where a run's settings are frozen. The preflight judged the same
    secret evidence moments earlier, so a refusal here means the two states
    diverged; the run is never frozen with a guessed site set.
    """


def unauthorized_wirings_without_service(
    admission: SecretSiteAdmission, policy: SecretWiringPolicy | None
) -> tuple[UnauthorizedSecretWiring, ...]:
    """Return secretless wiring refusals that remain enforceable without an inventory."""
    return tuple(item for item in admission.unauthorized if item.secret_name is None) if policy is not None else ()


def _reference_identity(reference: OptionSecretReference) -> tuple[object, ...]:
    return (reference.option_path, reference.secret_name, reference.requested_scope, reference.form)


def _outside_option_refusals(state: CompositionState, inventory_names: Collection[str]) -> list[SecretSiteRefusal]:
    """References in any position of the state outside a source, node or sink's options."""
    payload = state.to_dict()
    refusals: list[SecretSiteRefusal] = []

    def collect(component_id: str, component_type: str, prefix: str, tree: object) -> None:
        for reference in collect_option_secret_references(tree, inventory_names):
            refusals.append(
                SecretSiteRefusal(
                    kind="outside_options",
                    component_id=component_id,
                    component_type=component_type,
                    field_path=f"{prefix}.{reference.field_path}" if reference.option_path else prefix,
                    secret_name=reference.secret_name,
                )
            )

    for source_name, source in payload["sources"].items():
        for key, value in source.items():
            if key != "options":
                collect(source_name, "source", key, value)
    for node in payload["nodes"]:
        for key, value in node.items():
            if key != "options":
                collect(node["id"], node["node_type"], key, value)
    for output in payload["outputs"]:
        for key, value in output.items():
            if key != "options":
                collect(output["name"], "sink", key, value)
    for edge in payload["edges"]:
        for key, value in edge.items():
            collect(edge["id"], "edge", key, value)
    for key, value in payload["metadata"].items():
        collect("pipeline", "metadata", key, value)
    return refusals


def admit_secret_sites(
    *,
    authored: CompositionState,
    lowered: CompositionState,
    operator_profile_references: tuple[OperatorProfileSecretReference, ...],
    inventory_names: Collection[str],
    secret_wiring_policy: SecretWiringPolicy | None,
) -> SecretSiteAdmission:
    """Judge the (authored, lowered) pair and return the admitted sites with every refusal.

    ``inventory_names`` are the principal's secret names: they decide which
    exact ``${NAME}`` strings are references at all. They never widen what is
    admitted: a name is admitted only at the positions judged here.
    """
    disallowed: list[DisallowedSecretPlacement] = []
    unauthorized: list[UnauthorizedSecretWiring] = []
    refusals: list[SecretSiteRefusal] = _outside_option_refusals(authored, inventory_names)
    refusals.extend(_outside_option_refusals(lowered, inventory_names))
    sites: list[AdmittedSecretSite] = []

    profile_references: dict[tuple[str, str], set[tuple[object, ...]]] = {}
    for item in operator_profile_references:
        profile_references.setdefault((item.component_type, item.component_name), set()).add(_reference_identity(item.reference))

    def references_in(component: SourceSpec | NodeSpec | OutputSpec) -> tuple[OptionSecretReference, ...]:
        return tuple(collect_option_secret_references(component.options, inventory_names))

    def judge_authorization(
        component_id: str | None,
        component_type: str,
        plugin: str,
        authored_component: SourceSpec | NodeSpec | OutputSpec,
        authored_references: tuple[OptionSecretReference, ...],
    ) -> None:
        for reference in authored_references:
            denial = secret_wiring_authorization_error(
                secret_wiring_policy,
                secret_name=reference.secret_name,
                component_type=component_type,
                plugin=plugin,
                option_key=reference.field_path,
                component_id=component_id,
                component_options=authored_component.options,
            )
            if denial is not None:
                unauthorized.append(
                    UnauthorizedSecretWiring(component_id, component_type, plugin, reference.secret_name, reference.field_path, denial)
                )
        if (
            plugin == "azure_blob"
            and component_type in ("source", "sink")
            and azure_blob_managed_identity_requested(authored_component.options)
        ):
            denial = secret_wiring_authorization_error(
                secret_wiring_policy,
                secret_name=None,
                component_type=component_type,
                plugin=plugin,
                option_key="use_managed_identity",
                component_id=component_id,
                component_options=authored_component.options,
            )
            if denial is not None:
                unauthorized.append(UnauthorizedSecretWiring(component_id, component_type, plugin, None, "use_managed_identity", denial))

    def judge_placement(component_id: str | None, component_type: str, plugin: str, lowered: SourceSpec | NodeSpec | OutputSpec) -> None:
        violations = collect_disallowed_secret_ref_markers(
            lowered.options,
            inventory_names,
            additional_allowed_fields=allowed_secret_ref_fields(component_type, plugin),
            emitted_option_values=emitted_option_values_for_secret_placement(component_type, plugin, lowered.options),
        )
        if violations:
            disallowed.append(DisallowedSecretPlacement(component_id, component_type, plugin, tuple(violations)))

    def account(
        *,
        component_name: str,
        component_type: Literal["source", "transform", "sink"],
        authored_references: tuple[OptionSecretReference, ...],
        lowered_references: tuple[OptionSecretReference, ...],
        locate: _Locator,
    ) -> None:
        authored_identities = {_reference_identity(reference) for reference in authored_references}
        seam_identities = profile_references.pop((component_type, component_name), set())
        for reference in lowered_references:
            identity = _reference_identity(reference)
            if not reference.addressable:
                refusals.append(
                    SecretSiteRefusal("unaddressable", component_name, component_type, reference.field_path, reference.secret_name)
                )
                continue
            origin: Literal["authored", "operator_profile"]
            if identity in authored_identities:
                origin = "authored"
            elif reference.form == "marker" and identity in seam_identities:
                origin = "operator_profile"
            else:
                refusals.append(
                    SecretSiteRefusal("unaccounted", component_name, component_type, reference.field_path, reference.secret_name)
                )
                continue
            document_path = locate(reference.option_path)
            if document_path is None:
                continue
            sites.append(
                AdmittedSecretSite(
                    document_path=document_path,
                    secret_name=reference.secret_name,
                    requested_scope=reference.requested_scope,
                    form=reference.form,
                    origin=origin,
                )
            )

    if (
        set(authored.sources) != set(lowered.sources)
        or len(authored.nodes) != len(lowered.nodes)
        or len(authored.outputs) != len(lowered.outputs)
    ):
        raise SecretSiteAdmissionDiverged("Plugin-policy lowering changed the pipeline's components")

    for source_name, lowered_source in lowered.sources.items():
        authored_source = authored.sources[source_name]
        component_id = _source_policy_component_id(source_name)
        authored_references = references_in(authored_source)
        judge_placement(component_id, "source", lowered_source.plugin, lowered_source)
        judge_authorization(component_id, "source", authored_source.plugin, authored_source, authored_references)
        account(
            component_name=source_name,
            component_type="source",
            authored_references=authored_references,
            lowered_references=references_in(lowered_source),
            locate=partial(source_option_document_path, source_name, lowered_source),
        )
    for authored_node, lowered_node in zip(authored.nodes, lowered.nodes, strict=True):
        if authored_node.id != lowered_node.id:
            raise SecretSiteAdmissionDiverged("Plugin-policy lowering reordered the pipeline's nodes")
        authored_references = references_in(authored_node)
        judge_placement(lowered_node.id, "transform", lowered_node.plugin or "<unset>", lowered_node)
        judge_authorization(authored_node.id, "transform", authored_node.plugin or "<unset>", authored_node, authored_references)
        account(
            component_name=lowered_node.id,
            component_type="transform",
            authored_references=authored_references,
            lowered_references=references_in(lowered_node),
            locate=partial(node_option_document_path, lowered_node),
        )
    for authored_output, lowered_output in zip(authored.outputs, lowered.outputs, strict=True):
        if authored_output.name != lowered_output.name:
            raise SecretSiteAdmissionDiverged("Plugin-policy lowering reordered the pipeline's sinks")
        authored_references = references_in(authored_output)
        judge_placement(lowered_output.name, "sink", lowered_output.plugin, lowered_output)
        judge_authorization(authored_output.name, "sink", authored_output.plugin, authored_output, authored_references)
        account(
            component_name=lowered_output.name,
            component_type="sink",
            authored_references=authored_references,
            lowered_references=references_in(lowered_output),
            locate=partial(output_option_document_path, lowered_output),
        )
    if profile_references:
        # The seam reported a reference for a component the lowered state does not have.
        raise SecretSiteAdmissionDiverged("Operator-profile lowering reported a secret reference for an unknown component")

    return SecretSiteAdmission(
        sites=AdmittedSecretSites(tuple(sites)),
        disallowed=tuple(disallowed),
        unauthorized=tuple(unauthorized),
        refusals=tuple(dict.fromkeys(refusals)),
    )


def admit_frozen_secret_sites(
    *,
    authored: CompositionState,
    lowered: CompositionState,
    operator_profile_references: tuple[OperatorProfileSecretReference, ...],
    secret_service: WebSecretResolver,
    user_id: str | None,
    secret_wiring_policy: SecretWiringPolicy | None,
) -> AdmittedSecretSites | None:
    """Recompute admission for the exact state pair a run's frozen document is generated from.

    ``None`` when there is no principal, after enforcing
    secretless wiring rules that need no inventory. Other refusals require the
    service-backed evidence used by preflight.
    """
    inventory_names = frozenset() if user_id is None else frozenset(item.name for item in secret_service.list_refs(user_id))
    admission = admit_secret_sites(
        authored=authored,
        lowered=lowered,
        operator_profile_references=operator_profile_references,
        inventory_names=inventory_names,
        secret_wiring_policy=secret_wiring_policy,
    )
    unauthorized = unauthorized_wirings_without_service(admission, secret_wiring_policy) if user_id is None else admission.unauthorized
    if unauthorized or (admission.refused and user_id is not None):
        denials = "; ".join(item.denial for item in unauthorized)
        detail = f": {denials}" if denials else ""
        raise SecretSiteAdmissionDiverged(f"Secret-site admission refused a state its preflight admitted{detail}")
    if user_id is None:
        return None
    return admission.sites
