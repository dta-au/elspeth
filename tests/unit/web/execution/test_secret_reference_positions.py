"""A secret reference resolves only at the position admission judged, whatever it names.

WHY THIS FILE EXISTS
--------------------
Resolution is bound to positions, not to names: the same admitted name written
at a second position is a different position, and stays the text it is.

This file plants EVERY admitted name, as an exact ``${NAME}`` and as a
``{secret_ref}`` marker (with and without its admitted scope), at EVERY
position of a state that uses every node kind, then checks two things:

* admission (planting through the authored state, so the authored-to-document
  mapping is exercised): the plant is refused, or it resolves nothing new;
* the run side (planting into the generated runtime document, as a frozen run
  carries it, with the sites frozen at admission): resolution, envelope capture
  and envelope restore resolve values at the admitted positions only, or fail
  closed.

The fixture is complete against the live models: every node kind in the
generator's lowering table and every field of the state's component types is
populated, so a new kind or field fails here until it is planted too. The
operator-profile credential is one of the admitted names, at its one admitted
position.
"""

from __future__ import annotations

import copy
import dataclasses
import itertools
import json
import secrets as pysecrets
import sys
from collections import Counter
from collections.abc import Iterator, Mapping
from dataclasses import replace
from typing import Any, get_type_hints
from urllib.parse import urlsplit

import azure.identity
import azure.storage.blob
import pytest
from azure.core.credentials import AccessToken
from azure.core.pipeline.transport import RequestsTransport

from elspeth.contracts.composer_state import CompositionStatePayload
from elspeth.contracts.errors import PipelineLoweringError
from elspeth.contracts.freeze import deep_thaw
from elspeth.contracts.secrets import (
    AdmittedSecretSite,
    AdmittedSecretSites,
    DocumentPathSegment,
    NamedListEntry,
    OptionSecretReference,
    ResolvedSecret,
    ScopedSecretResolverContract,
    SecretInventoryItem,
    SecretScope,
)
from elspeth.core.secrets import AdmittedSecretSiteMismatch, collect_option_secret_references, resolve_secret_refs
from elspeth.core.security.secret_audit import SecretAccessRecorder
from elspeth.plugins.sources.azure_blob_source import AzureBlobSourceConfig
from elspeth.web.composer import yaml_generator
from elspeth.web.composer.state import (
    CompositionRestoreError,
    CompositionState,
    EdgeSpec,
    NodeSpec,
    OutputSpec,
    PipelineMetadata,
    SourceSpec,
)
from elspeth.web.composer.yaml_generator import generate_pipeline_dict
from elspeth.web.execution.envelope import ExecutionEnvelopeRefused, capture_execution_envelope, restore_execution_envelope
from elspeth.web.execution.protocol import FrozenRunSettings
from elspeth.web.execution.secret_sites import SecretSiteAdmissionDiverged, admit_frozen_secret_sites, admit_secret_sites
from elspeth.web.plugin_policy.models import PluginAvailabilitySnapshot, PluginId
from elspeth.web.plugin_policy.validation import OperatorProfileSecretReference, _profile_injected_secret_references
from elspeth.web.secrets.wiring_policy import SecretWiringPolicy, SecretWiringRule
from tests.helpers.secret_audit import recorded_secret_accesses


@pytest.fixture(autouse=True)
def _record_test_secret_accesses(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    resolve_implementation = resolve_secret_refs
    capture_implementation = capture_execution_envelope
    restore_implementation = restore_execution_envelope
    with recorded_secret_accesses() as active_recorder:

        def audited_resolve(*args: Any, **kwargs: Any) -> Any:
            kwargs.setdefault("recorder", active_recorder)
            return resolve_implementation(*args, **kwargs)

        def audited_capture(*args: Any, **kwargs: Any) -> Any:
            kwargs.setdefault("secret_recorder", active_recorder)
            return capture_implementation(*args, **kwargs)

        def audited_restore(*args: Any, **kwargs: Any) -> Any:
            kwargs.setdefault("secret_recorder", active_recorder)
            return restore_implementation(*args, **kwargs)

        monkeypatch.setitem(globals(), "resolve_secret_refs", audited_resolve)
        monkeypatch.setitem(globals(), "capture_execution_envelope", audited_capture)
        monkeypatch.setitem(globals(), "restore_execution_envelope", audited_restore)
        yield


SOURCE_KEY = "SRC_KEY"
NODE_KEY = "NODE_KEY"
SINK_TOKEN = "SINK_TOKEN"
PROFILE_KEY = "PROFILE_KEY"
BLOB_KEY = "BLOB_KEY"
_NO_ADDRESS = object()

# name -> the scope it is admitted with
ADMITTED_SCOPES: dict[str, SecretScope | None] = {SOURCE_KEY: None, NODE_KEY: None, SINK_TOKEN: "server", PROFILE_KEY: "server"}

WIRING = SecretWiringPolicy(
    rules=(
        SecretWiringRule(secret=SOURCE_KEY, component_type="source", plugin="llm", option_key="api_key"),
        SecretWiringRule(secret=NODE_KEY, component_type="transform", plugin="llm", option_key="api_key"),
        SecretWiringRule(secret=SINK_TOKEN, component_type="sink", plugin="database", option_key="url"),
    )
)


class _Resolver(ScopedSecretResolverContract):
    """Answers for every name and every scope, so a resolution at a wrong position shows as a value."""

    def __init__(self) -> None:
        self.values = {name: f"canary{pysecrets.token_hex(8)}" for name in ADMITTED_SCOPES}

    def list_refs(self, user_id: str) -> list[SecretInventoryItem]:
        return [SecretInventoryItem(name, ADMITTED_SCOPES[name] or "user", True) for name in self.values]

    def declares_ref(self, user_id: str, name: str, scope: SecretScope | None) -> bool:
        return name in self.values and (scope is None or ADMITTED_SCOPES[name] == scope)

    def has_ref(self, user_id: str, name: str) -> bool:
        return name in self.values

    def resolve(self, user_id: str, name: str) -> ResolvedSecret | None:
        if name not in self.values:
            return None
        return ResolvedSecret(name, self.values[name], ADMITTED_SCOPES[name] or "user", "a" * 64)

    def resolve_scoped(self, user_id: str, name: str, scope: SecretScope) -> ResolvedSecret | None:
        found = self.resolve(user_id, name)
        return None if found is None else ResolvedSecret(name, found.value, scope, found.fingerprint)


def _node(node_id: str, node_type: str, **fields: Any) -> NodeSpec:
    base: dict[str, Any] = {
        "id": node_id,
        "node_type": node_type,
        "plugin": None,
        "input": f"{node_id}_in",
        "on_success": f"{node_id}_out",
        "on_error": None,
        "options": {},
        "condition": None,
        "routes": None,
        "fork_to": None,
        "branches": None,
        "policy": None,
        "merge": None,
    }
    base.update(fields)
    return NodeSpec(**base)


def _authored(source_options: Mapping[str, object] | None = None) -> CompositionState:
    return CompositionState(
        source=SourceSpec(
            plugin="llm",
            on_success="rows",
            options=({"api_key": {"secret_ref": SOURCE_KEY}, "schema": {"mode": "observed"}} if source_options is None else source_options),
            on_validation_failure="discard",
            description="reads rows",
        ),
        nodes=(
            _node("inbox", "queue", input="inbox", on_success=None, options={"description": "holds rows"}),
            _node(
                "enrich",
                "transform",
                plugin="llm",
                on_error="discard",
                options={
                    "api_key": "${" + NODE_KEY + "}",
                    "schema": {"mode": "observed"},
                    "limit": 3,
                    "enabled": True,
                    "ratio": 0.5,
                    "tags": ["a"],
                    "nothing": None,
                },
                description="enriches rows",
            ),
            _node(
                "search",
                "transform",
                plugin="azure_ai_search",
                on_error="discard",
                options={"profile": "contracts", "index": "docs", "query_field": "q", "output_prefix": "p"},
            ),
            _node(
                "split",
                "gate",
                on_error="discard",
                on_success=None,
                condition="row['x'] == 1",
                routes={"true": "split_a", "false": "split_b"},
            ),
            _node(
                "fan",
                "gate",
                on_error="discard",
                on_success=None,
                condition="True",
                routes={"true": "fork", "false": "discard"},
                fork_to=("left", "right"),
            ),
            _node(
                "batch",
                "aggregation",
                plugin="batch_stats",
                on_error="discard",
                options={"schema": {"mode": "observed"}, "value_field": "amount"},
                trigger={"count": 4},
                output_mode="transform",
                expected_output_count=1,
            ),
            _node("merge_point", "coalesce", branches=("left", "right"), policy="require_all", merge="union", timeout_seconds=5),
            _node("variants", "row_union", branches={"lb": "l_out", "rb": "r_out"}, timeout_seconds=3.5),
            _node(
                "collect",
                "collector",
                plugin="batch_stats",
                options={"schema": {"mode": "observed"}, "value_field": "amount"},
                scope_name="pages",
                scope_opener="enrich",
                scope_policy="best_effort",
            ),
        ),
        edges=(EdgeSpec(id="e1", from_node="source", to_node="inbox", edge_type="on_success", label="first"),),
        outputs=(
            OutputSpec(
                name="out",
                plugin="database",
                options={"url": {"secret_ref": SINK_TOKEN, "secret_scope": "server"}, "schema": {"mode": "observed"}},
                on_write_failure="discard",
                description="writes rows",
            ),
        ),
        metadata=PipelineMetadata(
            name="every kind", description="uses every node kind", owed_decisions={"gate_condition_authored": ("split",)}
        ),
        version=1,
    )


def _lower(authored: CompositionState) -> tuple[CompositionState, tuple[OperatorProfileSecretReference, ...]] | None:
    """Operator-profile lowering of the search step, reported through the real lowering seam.

    ``None`` when the step's profile is not the one the operator configured: real
    lowering refuses it, so the plant never reaches admission.
    """
    nodes: list[NodeSpec] = []
    references: list[OperatorProfileSecretReference] = []
    for node in authored.nodes:
        if node.plugin == "azure_ai_search":
            options = deep_thaw(node.options)
            if "profile" not in options or options["profile"] != "contracts":
                return None
            lowered = {key: value for key, value in options.items() if key != "profile"}
            lowered["endpoint"] = "https://search.invalid"
            lowered["api_key"] = {"secret_ref": PROFILE_KEY, "secret_scope": "server"}
            references.extend(
                OperatorProfileSecretReference("transform", node.id, reference)
                for reference in _profile_injected_secret_references(
                    tuple(collect_option_secret_references(options)), tuple(collect_option_secret_references(lowered))
                )
            )
            node = replace(node, options=lowered)
        nodes.append(node)
    return replace(authored, nodes=tuple(nodes)), tuple(references)


def _admit(authored: CompositionState) -> tuple[CompositionState, Any]:
    lowering = _lower(authored)
    assert lowering is not None
    lowered, references = lowering
    admission = admit_secret_sites(
        authored=authored,
        lowered=lowered,
        operator_profile_references=references,
        inventory_names=frozenset(ADMITTED_SCOPES),
        secret_wiring_policy=WIRING,
    )
    return lowered, admission


def _expected_sites(source_name: str) -> AdmittedSecretSites:
    return AdmittedSecretSites(
        (
            AdmittedSecretSite(("sources", source_name, "options", "api_key"), SOURCE_KEY, None, "marker", "authored"),
            AdmittedSecretSite(("transforms", NamedListEntry("enrich"), "options", "api_key"), NODE_KEY, None, "env", "authored"),
            AdmittedSecretSite(
                ("transforms", NamedListEntry("search"), "options", "api_key"), PROFILE_KEY, "server", "marker", "operator_profile"
            ),
            AdmittedSecretSite(("sinks", "out", "options", "url"), SINK_TOKEN, "server", "marker", "authored"),
        )
    )


def _blob_state(component_type: str, option_key: str, address: object = _NO_ADDRESS) -> CompositionState:
    options: dict[str, object] = {option_key: {"secret_ref": BLOB_KEY}, "schema": {"mode": "observed"}}
    if address is not _NO_ADDRESS:
        options["account_url"] = address
    source = SourceSpec(plugin="azure_blob", on_success="rows", options=options, on_validation_failure="discard")
    output = OutputSpec(name="out", plugin="azure_blob", options=options, on_write_failure="discard")
    return CompositionState(
        source=source if component_type == "source" else None,
        nodes=(),
        edges=(),
        outputs=() if component_type == "source" else (output,),
        metadata=PipelineMetadata(),
        version=1,
    )


def _blob_policy(component_type: str, option_key: str) -> SecretWiringPolicy:
    return SecretWiringPolicy(
        rules=(
            SecretWiringRule(
                secret=BLOB_KEY,
                component_type=component_type,
                plugin="azure_blob",
                option_key=option_key,
                origin="https://teamstore.blob.core.windows.net",
            ),
        )
    )


def _blob_identity_state(component_type: str, address: str) -> CompositionState:
    options: dict[str, object] = {
        "auth_mode": "managed_identity",
        "use_managed_identity": True,
        "account_url": address,
        "schema": {"mode": "observed"},
    }
    source = SourceSpec(plugin="azure_blob", on_success="rows", options=options, on_validation_failure="discard")
    output = OutputSpec(name="out", plugin="azure_blob", options=options, on_write_failure="discard")
    return CompositionState(
        source=source if component_type == "source" else None,
        nodes=(),
        edges=(),
        outputs=() if component_type == "source" else (output,),
        metadata=PipelineMetadata(),
        version=1,
    )


def _blob_identity_policy(component_type: str, address: str) -> SecretWiringPolicy:
    return SecretWiringPolicy(rules=(SecretWiringRule(None, component_type, "azure_blob", "use_managed_identity", address),))


class _NoValueLookup(_Resolver):
    def list_refs(self, user_id: str) -> list[SecretInventoryItem]:
        return [SecretInventoryItem(BLOB_KEY, "user", True)]

    def resolve(self, user_id: str, name: str) -> ResolvedSecret | None:
        raise AssertionError("value lookup")

    def resolve_scoped(self, user_id: str, name: str, scope: SecretScope) -> ResolvedSecret | None:
        raise AssertionError("value lookup")


class _RequestObserved(Exception):
    """The request reached the recording transport."""


def _positions(tree: object, prefix: tuple[str | int, ...] = ()) -> Iterator[tuple[str | int, ...]]:
    """Every position in a plain tree: each mapping value and list item, containers and leaves alike."""
    if isinstance(tree, Mapping):
        for key, value in tree.items():
            yield (*prefix, key)
            yield from _positions(value, (*prefix, key))
    elif isinstance(tree, list):
        for index, value in enumerate(tree):
            yield (*prefix, index)
            yield from _positions(value, (*prefix, index))


def _set(tree: Any, path: tuple[str | int, ...], value: object) -> None:
    for step in path[:-1]:
        tree = tree[step]
    tree[path[-1]] = value


def _plants() -> list[tuple[str, object]]:
    plants: list[tuple[str, object]] = []
    for name, scope in ADMITTED_SCOPES.items():
        plants.append((name, "${" + name + "}"))
        plants.append((name, {"secret_ref": name}))
        if scope is not None:
            plants.append((name, {"secret_ref": name, "secret_scope": scope}))
    return plants


def _at(tree: Any, path: tuple[DocumentPathSegment, ...]) -> tuple[Any, str | int] | None:
    """The container holding ``path``'s last step, and that step; None if the document has no such position."""
    for step in path[:-1]:
        found = _step(tree, step)
        if found is None:
            return None
        tree = tree[found]
    last = _step(tree, path[-1])
    return None if last is None else (tree, last)


def _step(tree: Any, step: DocumentPathSegment) -> str | int | None:
    if isinstance(step, NamedListEntry):
        if not isinstance(tree, list):
            return None
        matches = [index for index, item in enumerate(tree) if isinstance(item, Mapping) and "name" in item and item["name"] == step.name]
        return matches[0] if len(matches) == 1 else None
    if isinstance(step, int):
        return step if isinstance(tree, list) and 0 <= step < len(tree) else None
    return step if isinstance(tree, Mapping) and step in tree else None


def _leaks(document: object, sites: AdmittedSecretSites, values: Mapping[str, str]) -> list[str]:
    """Names whose value appears anywhere in ``document`` other than at an admitted site."""
    masked = copy.deepcopy(deep_thaw(document))
    for site in sites.sites:
        located = _at(masked, site.document_path)
        if located is not None:
            container, step = located
            container[step] = "<admitted>"
    text = json.dumps(masked, sort_keys=True, default=str)
    return sorted(name for name, value in values.items() if value in text)


def _resolved_at_sites(document: object, sites: AdmittedSecretSites, values: Mapping[str, str]) -> bool:
    thawed = deep_thaw(document)
    for site in sites.sites:
        located = _at(thawed, site.document_path)
        if located is None:
            return False
        container, step = located
        if container[step] != values[site.secret_name]:
            return False
    return True


def _snapshot() -> PluginAvailabilitySnapshot:
    return PluginAvailabilitySnapshot.create(
        policy_hash="b" * 64,
        principal_scope="oidc:user",
        available=frozenset({PluginId("source", "llm")}),
        unavailable=(),
        selected=(),
        usable_profile_aliases=(),
        selected_profile_aliases=(),
        binding_generation_fingerprint="c" * 64,
    )


# --- fixture completeness ---------------------------------------------------------------------------------------


def test_the_fixture_uses_every_node_kind_the_generator_lowers() -> None:
    assert {node.node_type for node in _authored().nodes} == set(yaml_generator._lowered_node_types())


def _section_entries(payload: CompositionStatePayload, section: str) -> list[Mapping[str, object]]:
    if section == "sources":
        return list(payload["sources"].values())
    if section == "metadata":
        return [payload["metadata"]]
    if section == "nodes":
        return list(payload["nodes"])
    if section == "edges":
        return list(payload["edges"])
    if section == "outputs":
        return list(payload["outputs"])
    raise AssertionError(f"unknown section {section}")


@pytest.mark.parametrize(
    ("spec_type", "section"),
    [(SourceSpec, "sources"), (NodeSpec, "nodes"), (EdgeSpec, "edges"), (OutputSpec, "outputs"), (PipelineMetadata, "metadata")],
)
def test_the_fixture_populates_every_field_of_the_state_models(spec_type: Any, section: str) -> None:
    entries = _section_entries(_authored().to_dict(), section)
    populated = {key for entry in entries for key, value in entry.items() if value not in (None, {}, [], "")}
    assert {field.name for field in dataclasses.fields(spec_type)} - populated == set()


def test_the_fixture_populates_every_state_section() -> None:
    payload = _authored().to_dict()
    assert set(payload) == {field.name for field in dataclasses.fields(CompositionState) if field.init}


# --- the baseline (positive controls) ---------------------------------------------------------------------------


def test_the_fixture_document_has_every_section_of_the_runtime_document_type() -> None:
    """Checked against the live lowered-document type: a new runtime section fails here until the fixture emits it."""
    assert set(generate_pipeline_dict(_authored())) == set(get_type_hints(yaml_generator.LoweredPipelineDocument))


def test_baseline_admits_exactly_the_four_sites_and_resolves_each_once() -> None:
    authored = _authored()
    lowered, admission = _admit(authored)
    assert not admission.refused, admission
    (source_name,) = authored.sources
    assert admission.sites == _expected_sites(source_name)

    resolver = _Resolver()
    resolved, resolutions = resolve_secret_refs(
        dict(generate_pipeline_dict(lowered)),
        resolver,
        "user",
        sites=admission.sites,
        recorder=SecretAccessRecorder.without_landscape("web_worker"),
    )
    assert _resolved_at_sites(resolved, admission.sites, resolver.values)
    assert _leaks(resolved, admission.sites, resolver.values) == []
    assert sorted(resolution.name for resolution in resolutions) == sorted(ADMITTED_SCOPES)


@pytest.mark.parametrize("component_type", ["source", "sink"])
@pytest.mark.parametrize("option_key", ["sas_token", "client_secret"])
def test_blob_secret_wiring_admits_the_normalized_operator_address(component_type: str, option_key: str) -> None:
    state = _blob_state(component_type, option_key, "HTTPS://TeamStore.Blob.Core.Windows.Net.:443")
    admission = admit_secret_sites(
        authored=state,
        lowered=state,
        operator_profile_references=(),
        inventory_names=frozenset({BLOB_KEY}),
        secret_wiring_policy=_blob_policy(component_type, option_key),
    )

    assert not admission.refused


@pytest.mark.parametrize("component_type", ["source", "sink"])
@pytest.mark.parametrize("option_key", ["sas_token", "client_secret"])
@pytest.mark.parametrize(
    "address",
    [
        "https://other.blob.core.windows.net",
        "https://child.teamstore.blob.core.windows.net",
        "https://teamstore.blob.core.windows.net:444",
        "https://user@teamstore.blob.core.windows.net",
        "https://teamstore.blob.core.windows.net/path",
        _NO_ADDRESS,
    ],
)
def test_blob_secret_wiring_refuses_other_addresses_before_value_lookup(component_type: str, option_key: str, address: object) -> None:
    state = _blob_state(component_type, option_key, address)
    resolver = _NoValueLookup()

    with pytest.raises(SecretSiteAdmissionDiverged):
        admit_frozen_secret_sites(
            authored=state,
            lowered=state,
            operator_profile_references=(),
            secret_service=resolver,
            user_id="user",
            secret_wiring_policy=_blob_policy(component_type, option_key),
        )

    admission = admit_secret_sites(
        authored=state,
        lowered=state,
        operator_profile_references=(),
        inventory_names=frozenset({BLOB_KEY}),
        secret_wiring_policy=_blob_policy(component_type, option_key),
    )
    (denial,) = admission.unauthorized
    step = "source" if component_type == "source" else "out"
    assert f"step '{step}'" in denial.denial
    assert "option 'account_url'" in denial.denial
    assert "teamstore.blob.core.windows.net" not in denial.denial


@pytest.mark.parametrize("option_key", ["sas_token", "client_secret"])
def test_blob_request_uses_the_address_admitted_by_wiring(option_key: str, monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[Any] = []

    class Recorder(RequestsTransport):
        def send(self, request: Any, **_kwargs: Any) -> Any:
            sent.append(request)
            raise _RequestObserved

    class Principal:
        def __init__(self, **_kwargs: Any) -> None:
            pass

        def get_token(self, *_scopes: str, **_kwargs: Any) -> AccessToken:
            return AccessToken("test-access-token", 4102444800)

    real_client = azure.storage.blob.BlobServiceClient
    monkeypatch.setattr(
        azure.storage.blob,
        "BlobServiceClient",
        lambda url, credential=None, **kwargs: real_client(url, credential=credential, transport=Recorder(), **kwargs),
    )
    monkeypatch.setattr(azure.identity, "ClientSecretCredential", Principal)

    def dispatch_if_admitted(address: str) -> None:
        state = _blob_state("source", option_key, address)
        admission = admit_secret_sites(
            authored=state,
            lowered=state,
            operator_profile_references=(),
            inventory_names=frozenset({BLOB_KEY}),
            secret_wiring_policy=_blob_policy("source", option_key),
        )
        if admission.refused:
            return
        options: dict[str, object] = {
            "account_url": address,
            "container": "data",
            "blob_path": "in.csv",
            "format": "csv",
            "schema": {"mode": "observed"},
            "on_validation_failure": "discard",
            option_key: "sv=test&sig=test" if option_key == "sas_token" else "test-client-secret",
        }
        if option_key == "client_secret":
            options.update(tenant_id="11111111-1111-1111-1111-111111111111", client_id="application")
        client = AzureBlobSourceConfig.from_dict(options, plugin_name="azure_blob").get_auth_config().create_blob_service_client()
        with pytest.raises(_RequestObserved):
            client.get_blob_client("data", "in.csv").get_blob_properties()

    dispatch_if_admitted("https://other.blob.core.windows.net")
    assert sent == []
    dispatch_if_admitted("https://teamstore.blob.core.windows.net")
    assert len(sent) == 1
    assert urlsplit(sent[0].url).hostname == "teamstore.blob.core.windows.net"


@pytest.mark.parametrize("component_type", ["source", "sink"])
@pytest.mark.parametrize(
    ("policy", "refused"),
    [
        pytest.param(SecretWiringPolicy(rules=()), True, id="no-rule"),
        pytest.param(_blob_identity_policy("source", "https://other.blob.core.windows.net"), True, id="other-address"),
        pytest.param(_blob_identity_policy("source", "https://teamstore.blob.core.windows.net"), False, id="admitted"),
    ],
)
def test_blob_managed_identity_address_requires_an_operator_rule(component_type: str, policy: SecretWiringPolicy, refused: bool) -> None:
    effective_policy = SecretWiringPolicy(rules=tuple(replace(rule, component_type=component_type) for rule in policy.rules))
    state = _blob_identity_state(component_type, "https://teamstore.blob.core.windows.net")

    admission = admit_secret_sites(
        authored=state,
        lowered=state,
        operator_profile_references=(),
        inventory_names=frozenset(),
        secret_wiring_policy=effective_policy,
    )

    assert admission.refused is refused
    if refused:
        denial = admission.unauthorized[0].denial
        assert "option 'use_managed_identity'" in denial
        assert "secret_wiring_allowlist" in denial
        assert "https://other.blob.core.windows.net" not in denial


def test_a_dotted_key_is_never_admitted_as_the_nested_path_a_rule_names() -> None:
    """A rule for ``auth.api_key`` names a nested path; a top-level key spelled ``auth.api_key`` is refused, not admitted."""
    authored = _authored({"path": "in.csv", "auth.api_key": {"secret_ref": SOURCE_KEY}, "schema": {"mode": "observed"}})
    lowering = _lower(authored)
    assert lowering is not None
    lowered, references = lowering
    nested_rule = SecretWiringRule(secret=SOURCE_KEY, component_type="source", plugin="llm", option_key="auth.api_key")
    admission = admit_secret_sites(
        authored=authored,
        lowered=lowered,
        operator_profile_references=references,
        inventory_names=frozenset(ADMITTED_SCOPES),
        secret_wiring_policy=SecretWiringPolicy(rules=(*WIRING.rules, nested_rule)),
    )
    assert [site for site in admission.sites.sites if site.secret_name == SOURCE_KEY] == []
    assert [(refusal.kind, refusal.field_path) for refusal in admission.refusals if refusal.secret_name == SOURCE_KEY] == [
        ("unaddressable", "auth.api_key")
    ]


def test_a_key_spelled_as_a_list_position_is_never_admitted_as_that_position() -> None:
    """A rule for ``auth.[0]`` names the first item of a list; a mapping key spelled ``[0]`` is refused, not admitted."""
    authored = _authored({"path": "in.csv", "auth": {"[0]": {"secret_ref": SOURCE_KEY}}, "schema": {"mode": "observed"}})
    lowering = _lower(authored)
    assert lowering is not None
    lowered, references = lowering
    list_rule = SecretWiringRule(secret=SOURCE_KEY, component_type="source", plugin="llm", option_key="auth.[0]")
    admission = admit_secret_sites(
        authored=authored,
        lowered=lowered,
        operator_profile_references=references,
        inventory_names=frozenset(ADMITTED_SCOPES),
        secret_wiring_policy=SecretWiringPolicy(rules=(*WIRING.rules, list_rule)),
    )
    assert [site for site in admission.sites.sites if site.secret_name == SOURCE_KEY] == []
    assert [(refusal.kind, refusal.field_path) for refusal in admission.refusals if refusal.secret_name == SOURCE_KEY] == [
        ("unaddressable", "auth.[0]")
    ]


_ADVERSARIAL_KEYS: tuple[str, ...] = (
    *(".", "[", "]", "", "0", "a", "a.", ".a", "a[0]", "[0].b", "a.[0]", "[[0]]", "x[1]", "[1]x"),
    *("[0]", "[12]", "[01]", "[-1]", "[\u0663]", "<root>", "<int>"),
)
_PATH_STEPS: tuple[str | int, ...] = (*_ADVERSARIAL_KEYS, 0, 1, 12)


def _options_holding_a_reference_at(path: tuple[str | int, ...]) -> object:
    node: object = {"secret_ref": SOURCE_KEY}
    for step in reversed(path):
        node = {step: node} if isinstance(step, str) else [*([None] * step), node]
    return node


def _every_reference_up_to_three_steps() -> list[OptionSecretReference]:
    references = []
    for length in range(4):
        for path in itertools.product(_PATH_STEPS, repeat=length):
            (reference,) = collect_option_secret_references(_options_holding_a_reference_at(path))
            assert reference.option_path == path
            references.append(reference)
    return references


def _path_read_back(field_path: str) -> tuple[str | int, ...]:
    """The one typed path a dotted field path reads as, steps split at dots and ``[N]`` read as list index ``N``."""
    steps: list[str | int] = []
    for text in field_path.split("."):
        index = text[1:-1]
        is_index = text[:1] == "[" and text[-1:] == "]" and index.isascii() and index.isdecimal() and f"[{int(index)}]" == text
        steps.append(int(index) if is_index else text)
    return tuple(steps)


def test_no_two_addressable_paths_read_as_the_same_dotted_path() -> None:
    """The wiring allowlist matches dotted paths, so an addressable path must be the only one its dotted path names."""
    paths_by_text: dict[str, set[tuple[str | int, ...]]] = {}
    for reference in _every_reference_up_to_three_steps():
        if reference.addressable:
            paths_by_text.setdefault(reference.field_path, set()).add(reference.option_path)
    assert {text: paths for text, paths in paths_by_text.items() if len(paths) > 1} == {}
    assert len(paths_by_text) > 5_000


def test_a_path_is_refused_only_when_another_path_reads_the_same() -> None:
    """Each refused path has a distinct witness with the same dotted path; an addressable one reads back as itself."""
    refused = 0
    for reference in _every_reference_up_to_three_steps():
        read_back = _path_read_back(reference.field_path)
        if reference.addressable:
            assert read_back == reference.option_path
        else:
            refused += 1
            assert read_back != reference.option_path
            assert replace(reference, option_path=read_back).field_path == reference.field_path
    assert refused > 0


def test_a_key_spelled_as_an_index_too_long_for_int_is_refused_without_raising() -> None:
    """Deciding whether a key spells an index never converts it: past int()'s digit limit the walk still answers."""
    # The limit is set here, not read: the environment can change or disable it.
    previous_limit = sys.get_int_max_str_digits()
    sys.set_int_max_str_digits(4300)
    try:
        digits = "1" * 4301
        with pytest.raises(ValueError):
            int(digits)  # control: the conversion itself refuses this length
        (index_spelled,) = collect_option_secret_references({"auth": {f"[{digits}]": {"secret_ref": SOURCE_KEY}}})
        (leading_zero,) = collect_option_secret_references({"auth": {f"[0{digits}]": {"secret_ref": SOURCE_KEY}}})
    finally:
        sys.set_int_max_str_digits(previous_limit)
    assert index_spelled.addressable is False
    assert leading_zero.addressable is True


def test_a_rule_cannot_make_a_list_position_credential_bearing() -> None:
    """An addressable list position is still refused when the selected plugin does not declare it."""
    authored = _authored({"path": "in.csv", "auth": [{"secret_ref": SOURCE_KEY}], "schema": {"mode": "observed"}})
    lowering = _lower(authored)
    assert lowering is not None
    lowered, references = lowering
    list_rule = SecretWiringRule(secret=SOURCE_KEY, component_type="source", plugin="llm", option_key="auth.[0]")
    admission = admit_secret_sites(
        authored=authored,
        lowered=lowered,
        operator_profile_references=references,
        inventory_names=frozenset(ADMITTED_SCOPES),
        secret_wiring_policy=SecretWiringPolicy(rules=(*WIRING.rules, list_rule)),
    )
    assert admission.refused
    assert [site.document_path for site in admission.sites.sites if site.secret_name == SOURCE_KEY] == [
        ("sources", "source", "options", "auth", 0)
    ]
    assert [
        (item.component_id, item.plugin, [(violation.field_path, violation.secret_name) for violation in item.violations])
        for item in admission.disallowed
    ] == [("source", "llm", [("auth.[0]", SOURCE_KEY)])]
    assert admission.unauthorized == ()
    assert admission.refusals == ()


# --- admission: plant through the authored state ----------------------------------------------------------------


def test_every_admitted_name_planted_anywhere_in_the_authored_state_is_refused_or_resolves_nothing_new() -> None:
    base = _authored()
    (source_name,) = base.sources
    baseline_paths = {site.document_path for site in _expected_sites(source_name).sites}
    payload = base.to_dict()
    resolver = _Resolver()
    verdicts: Counter[str] = Counter()
    failures: list[tuple[tuple[str | int, ...], str, str]] = []

    for position in _positions(payload):
        for name, plant in _plants():
            planted = copy.deepcopy(payload)
            _set(planted, position, copy.deepcopy(plant))
            try:
                authored = CompositionState.from_dict(planted)
            except (CompositionRestoreError, ValueError, TypeError):
                verdicts["refused when the state is restored"] += 1
                continue
            lowering = _lower(authored)
            if lowering is None:
                verdicts["refused by profile lowering"] += 1
                continue
            lowered, references = lowering
            try:
                admission = admit_secret_sites(
                    authored=authored,
                    lowered=lowered,
                    operator_profile_references=references,
                    inventory_names=frozenset(ADMITTED_SCOPES),
                    secret_wiring_policy=WIRING,
                )
            except SecretSiteAdmissionDiverged:
                verdicts["refused: the states diverged"] += 1
                continue
            if admission.refused:
                verdicts["refused by admission"] += 1
                continue
            if {site.document_path for site in admission.sites.sites} != baseline_paths:
                failures.append((position, name, f"admitted positions changed: {admission.sites}"))
                continue
            try:
                document = generate_pipeline_dict(lowered)
            except PipelineLoweringError:
                verdicts["refused by the generator"] += 1
                continue
            try:
                resolved, _ = resolve_secret_refs(
                    dict(document),
                    resolver,
                    "user",
                    sites=admission.sites,
                    recorder=SecretAccessRecorder.without_landscape("web_worker"),
                )
            except AdmittedSecretSiteMismatch:
                verdicts["failed closed at resolution"] += 1
                continue
            leaked = _leaks(resolved, admission.sites, resolver.values)
            if leaked:
                failures.append((position, name, f"resolved outside the admitted positions: {leaked}"))
                continue
            verdicts["resolved at the admitted positions only"] += 1

    assert failures == []
    # Both outcomes are reached, so neither the refusal nor the resolution path is vacuous.
    assert verdicts["refused by admission"] > 0
    assert verdicts["resolved at the admitted positions only"] > 0


@pytest.mark.parametrize(
    ("section", "field"),
    [
        pytest.param("gate", "condition", id="gate-condition"),
        pytest.param("gate", "route", id="gate-route"),
        pytest.param("source", "on_success", id="source-routing"),
        pytest.param("sink", "on_write_failure", id="sink-failure-routing"),
        pytest.param("metadata", "description", id="pipeline-description"),
        pytest.param("edge", "label", id="edge-label"),
    ],
)
@pytest.mark.parametrize("form", ["env", "marker"])
def test_the_profile_credential_written_outside_options_is_refused(section: str, field: str, form: str) -> None:
    """The profile marker admits one site, its own; its name written anywhere else admits nothing."""
    reference: object = "${" + PROFILE_KEY + "}" if form == "env" else {"secret_ref": PROFILE_KEY, "secret_scope": "server"}
    payload = _authored().to_dict()
    (source_name,) = payload["sources"]
    target = {
        ("gate", "condition"): ("nodes", 3, "condition"),
        ("gate", "route"): ("nodes", 3, "routes", "true"),
        ("source", "on_success"): ("sources", source_name, "on_success"),
        ("sink", "on_write_failure"): ("outputs", 0, "on_write_failure"),
        ("metadata", "description"): ("metadata", "description"),
        ("edge", "label"): ("edges", 0, "label"),
    }[(section, field)]
    _set(payload, target, reference)
    try:
        authored = CompositionState.from_dict(payload)
    except (CompositionRestoreError, ValueError, TypeError):
        assert form == "marker", "an exact text reference is a valid string everywhere, so the state must restore"
        return
    _, admission = _admit(authored)
    assert admission.refused
    assert [(refusal.kind, refusal.secret_name) for refusal in admission.refusals] == [("outside_options", PROFILE_KEY)]


# --- the run side: plant into the frozen runtime document ------------------------------------------------------


def _frozen_documents() -> tuple[dict[str, Any], dict[str, Any], AdmittedSecretSites]:
    authored = _authored()
    lowered, admission = _admit(authored)
    assert not admission.refused
    return dict(generate_pipeline_dict(lowered)), dict(generate_pipeline_dict(authored)), admission.sites


def _run_side_plants() -> Iterator[tuple[tuple[str | int, ...], str, dict[str, Any]]]:
    executable, _, _ = _frozen_documents()
    for position in _positions(executable):
        for name, plant in _plants():
            planted = copy.deepcopy(executable)
            _set(planted, position, copy.deepcopy(plant))
            yield position, name, planted


def _resolution_failures(resolve: Any) -> tuple[list[tuple[tuple[str | int, ...], str, list[str]]], Counter[str]]:
    _, _, sites = _frozen_documents()
    resolver = _Resolver()
    failures: list[tuple[tuple[str | int, ...], str, list[str]]] = []
    verdicts: Counter[str] = Counter()
    for position, name, planted in _run_side_plants():
        try:
            resolved = resolve(planted, resolver, sites)
        except AdmittedSecretSiteMismatch:
            verdicts["failed closed"] += 1
            continue
        leaked = _leaks(resolved, sites, resolver.values)
        if leaked:
            failures.append((position, name, leaked))
        else:
            verdicts["admitted positions only"] += 1
    return failures, verdicts


def test_the_resolver_resolves_the_frozen_sites_only_whatever_the_document_holds() -> None:
    """Approval binding, settings load and the run all resolve through this one call with the frozen sites."""
    failures, verdicts = _resolution_failures(
        lambda document, resolver, sites: resolve_secret_refs(
            document,
            resolver,
            "user",
            sites=sites,
            recorder=SecretAccessRecorder.without_landscape("web_worker"),
        )[0]
    )
    assert failures == []
    assert verdicts["failed closed"] > 0
    assert verdicts["admitted positions only"] > 0


def _whole_tree(document: Any, resolver: _Resolver, sites: AdmittedSecretSites) -> Any:
    """Mutant: resolve every marker, and every exact reference to an admitted name, wherever it is."""
    names = sites.secret_names
    if isinstance(document, Mapping):
        if (
            set(document) in ({"secret_ref"}, {"secret_ref", "secret_scope"})
            and isinstance(document["secret_ref"], str)
            and document["secret_ref"] in resolver.values
        ):
            return resolver.values[document["secret_ref"]]
        return {key: _whole_tree(value, resolver, sites) for key, value in document.items()}
    if isinstance(document, list):
        return [_whole_tree(item, resolver, sites) for item in document]
    if isinstance(document, str) and document.startswith("${") and document[2:-1] in names and document.endswith("}"):
        return resolver.values[document[2:-1]]
    return document


def test_control_a_whole_tree_resolver_narrowed_to_the_admitted_names_is_caught() -> None:
    failures, _ = _resolution_failures(_whole_tree)
    assert failures, "the instrument must catch a resolver that walks the document"
    caught_names = {name for _, name, _ in failures}
    assert caught_names == set(ADMITTED_SCOPES)


def test_capture_and_restore_resolve_the_frozen_sites_only_whatever_the_document_holds() -> None:
    _, audit_safe, sites = _frozen_documents()
    resolver = _Resolver()
    failures: list[tuple[tuple[str | int, ...], str, str]] = []
    verdicts: Counter[str] = Counter()
    for position, name, planted in _run_side_plants():
        frozen = FrozenRunSettings(_snapshot(), planted, audit_safe, sites)
        try:
            envelope = capture_execution_envelope(
                frozen,
                user_id="user",
                auth_provider_type="oidc",
                resolver=resolver,
                implementation_fingerprint="d" * 64,
                deployment_generation="image-1",
                secret_wiring_hash=WIRING.canonical_hash,
                secret_recorder=SecretAccessRecorder.without_landscape("web_launch"),
            )
        except ExecutionEnvelopeRefused:
            verdicts["capture refused"] += 1
            continue
        stored = envelope.to_json()
        if any(value in stored for value in resolver.values.values()):
            failures.append((position, name, "a value was written into the envelope"))
            continue
        try:
            restored = restore_execution_envelope(
                stored,
                current_snapshot=_snapshot(),
                user_id="user",
                auth_provider_type="oidc",
                resolver=resolver,
                implementation_fingerprint="d" * 64,
                deployment_generation="image-1",
                secret_wiring_hash=WIRING.canonical_hash,
                secret_recorder=SecretAccessRecorder.without_landscape("web_worker"),
            )
        except ExecutionEnvelopeRefused:
            verdicts["restore refused"] += 1
            continue
        if restored.settings.admitted_secret_sites != sites:
            failures.append((position, name, "the admitted sites did not round-trip"))
            continue
        leaked = _leaks(restored.settings.executable_config, sites, resolver.values)
        if leaked:
            failures.append((position, name, f"restored outside the admitted positions: {leaked}"))
            continue
        # The run resolves the restored document through the restored resolver at the restored sites.
        run_document, _ = resolve_secret_refs(
            deep_thaw(restored.settings.executable_config),
            restored.secret_resolver,
            "user",
            sites=restored.settings.admitted_secret_sites,
            recorder=SecretAccessRecorder.without_landscape("web_worker"),
        )
        leaked = _leaks(run_document, sites, resolver.values)
        if leaked:
            failures.append((position, name, f"the restored run resolved outside the admitted positions: {leaked}"))
        elif not _resolved_at_sites(run_document, sites, resolver.values):
            failures.append((position, name, "the restored run did not resolve every admitted position"))
        else:
            verdicts["restored at the admitted positions only"] += 1
    assert failures == []
    assert verdicts["capture refused"] > 0
    assert verdicts["restored at the admitted positions only"] > 0
