"""An emitted option cannot carry a secret reference, whatever its own key.

Some plugin options are written to output: a source's ``field_mapping``
values become row keys and column names, and a sink's ``headers`` mapping
values become the artifact's header row. A secret reference nested in such an
option under a credential-shaped key (``api_key``) must be refused by secret
placement at both callers: the validation phase and the composer tools. The
refusal must hold even when an exact operator wiring rule authorizes the
destination, because the rule is a separate control.
"""

from __future__ import annotations

from typing import Any, cast

import pytest

from elspeth.contracts.secrets import ResolvedSecret, SecretInventoryItem, SecretScope
from elspeth.core.secrets import collect_secret_ref_marker_sites
from elspeth.web.composer.state import CompositionState, NodeSpec, OutputSpec, PipelineMetadata, SourceSpec
from elspeth.web.composer.tools._common import _secret_ref_placement_error
from elspeth.web.execution._validation_authoring import validate_secret_evidence
from elspeth.web.execution._validation_model import PhaseFailure, PhaseReport, PolicyLoweredState
from elspeth.web.secrets.service import ScopedSecretResolver
from elspeth.web.secrets.wiring_policy import SecretWiringComponentType, SecretWiringPolicy, SecretWiringRule

_SECRET = "PLACEMENT_KEY"
_MARKER = {"secret_ref": _SECRET, "secret_scope": "server"}
_ENV_REF = "${" + _SECRET + "}"


class _SecretService(ScopedSecretResolver):
    def __init__(self, available: frozenset[str]) -> None:
        self.available = available

    def list_refs(self, user_id: str) -> list[SecretInventoryItem]:
        return [SecretInventoryItem(name=name, scope="server", available=True, reason=None) for name in sorted(self.available)]

    def has_ref(self, user_id: str, name: str) -> bool:
        return name in self.available

    def resolve(self, user_id: str, name: str) -> ResolvedSecret | None:
        return self.resolve_scoped(user_id, name, "server")

    def has_ref_scoped(self, user_id: str, name: str, scope: SecretScope) -> bool:
        return name in self.available

    def resolve_scoped(self, user_id: str, name: str, scope: SecretScope) -> ResolvedSecret | None:
        if name not in self.available:
            return None
        return ResolvedSecret(name=name, value="test", scope=scope, fingerprint="a" * 64)


def _state(component_type: str, plugin: str, options: dict[str, Any]) -> CompositionState:
    source_options: dict[str, Any] = {"path": "/data/in.csv", "schema": {"mode": "observed"}}
    source_plugin = "csv"
    nodes: tuple[NodeSpec, ...] = ()
    outputs: tuple[OutputSpec, ...] = (
        OutputSpec(name="primary", plugin="csv", options={"path": "/data/out.csv"}, on_write_failure="discard"),
    )
    if component_type == "source":
        source_options = options
        source_plugin = plugin
    elif component_type == "transform":
        nodes = (
            NodeSpec(
                id="node",
                node_type="transform",
                plugin=plugin,
                input="node_in",
                on_success="primary",
                on_error="discard",
                options=options,
                condition=None,
                routes=None,
                fork_to=None,
                branches=None,
                policy=None,
                merge=None,
            ),
        )
    else:
        outputs = (OutputSpec(name="primary", plugin=plugin, options=options, on_write_failure="discard"),)
    return CompositionState(
        source=SourceSpec(
            plugin=source_plugin,
            on_success="node_in" if nodes else "primary",
            options=source_options,
            on_validation_failure="discard",
        ),
        nodes=nodes,
        edges=(),
        outputs=outputs,
        metadata=PipelineMetadata(),
        version=1,
    )


def _exact_rules(component_type: str, plugin: str, options: dict[str, Any]) -> SecretWiringPolicy:
    """Authorize every site in ``options`` exactly, so only placement can refuse."""
    sites = collect_secret_ref_marker_sites(options, frozenset({_SECRET}))
    assert sites, "the fixture must contain a wired secret site"
    return SecretWiringPolicy(
        rules=tuple(
            SecretWiringRule(
                secret=site.secret_name,
                component_type=cast(SecretWiringComponentType, component_type),
                plugin=plugin,
                option_key=site.field_path,
                origin=cast(str, options["account_url"])
                if plugin == "azure_blob" and site.field_path in ("sas_token", "client_secret")
                else None,
            )
            for site in sites
        )
    )


def _validate(component_type: str, plugin: str, options: dict[str, Any]) -> PhaseReport[Any] | PhaseFailure:
    state = _state(component_type, plugin, options)
    return validate_secret_evidence(
        PolicyLoweredState(
            authored_state=state,
            state=state,
            operator_profile_secret_references=(),
            profiled_s3_audit_identities=(),
            profiled_textract_audit_identities=(),
            operator_resolved_model_node_ids=frozenset(),
        ),
        secret_service=_SecretService(frozenset({_SECRET})),
        user_id="alice",
        secret_wiring_policy=_exact_rules(component_type, plugin, options),
    )


_EMITTED_CASES = [
    pytest.param(
        "source",
        "csv",
        {"path": "/data/in.csv", "field_mapping": {"api_key": _MARKER}},
        "field_mapping.api_key",
        id="csv-source-field-mapping-marker",
    ),
    pytest.param(
        "source",
        "csv",
        {"path": "/data/in.csv", "field_mapping": {"api_key": _ENV_REF}},
        "field_mapping.api_key",
        id="csv-source-field-mapping-env-ref",
    ),
    pytest.param(
        "sink",
        "csv",
        {"path": "/data/out.csv", "headers": {"id": "ID", "api_key": _MARKER}},
        "headers.api_key",
        id="csv-sink-headers-marker",
    ),
    pytest.param(
        "sink",
        "csv",
        {"path": "/data/out.csv", "headers": {"id": "ID", "api_key": _ENV_REF}},
        "headers.api_key",
        id="csv-sink-headers-env-ref",
    ),
    pytest.param(
        "transform",
        "reference_join",
        {"lookups": [{"table": "t", "default_values": {"api_key": _MARKER}}]},
        "default_values.api_key",
        id="reference-join-nested-lookup-default-marker",
    ),
]


@pytest.mark.parametrize(("component_type", "plugin", "options", "path_fragment"), _EMITTED_CASES)
def test_validation_refuses_secret_inside_emitted_option_under_exact_rule(
    component_type: str, plugin: str, options: dict[str, Any], path_fragment: str
) -> None:
    result = _validate(component_type, plugin, options)

    assert isinstance(result, PhaseFailure), "a secret inside an emitted option passed placement"
    assert [error.error_code for error in result.errors] == ["disallowed_secret_ref"]
    message = result.errors[0].message
    assert path_fragment in message
    assert _SECRET in message
    assert "written to output" in message


@pytest.mark.parametrize(
    ("component_type", "plugin", "options", "path_fragment"),
    [case for case in _EMITTED_CASES if "env-ref" not in str(case.id)],
)
def test_composer_placement_refuses_secret_marker_inside_emitted_option(
    component_type: str, plugin: str, options: dict[str, Any], path_fragment: str
) -> None:
    # The composer caller sees markers only; ``${NAME}`` forms reach it as
    # literal text and are refused by the plugin's own emitted-option validator.
    error = _secret_ref_placement_error(cast(Any, component_type), plugin, options)

    assert error is not None, "a secret marker inside an emitted option passed composer placement"
    assert path_fragment in error
    assert "written to output" in error


def test_credential_sibling_of_an_emitted_option_is_still_admitted() -> None:
    """Control: the same component keeps its real credential field."""
    options = {
        "account_url": "https://placement.blob.core.windows.net",
        "container": "c",
        "blob_path": "in.csv",
        "sas_token": _MARKER,
        "field_mapping": {"external": "internal"},
    }

    result = _validate("source", "azure_blob", options)

    assert isinstance(result, PhaseReport), [error.message for error in cast(PhaseFailure, result).errors]
    assert _secret_ref_placement_error("source", "azure_blob", options) is None


def test_marker_directly_at_an_emitted_option_keeps_the_existing_refusal_text() -> None:
    """The key-based refusal is unchanged for a marker sitting at the option itself."""
    error = _secret_ref_placement_error("sink", "csv", {"headers": _MARKER})

    assert error is not None
    assert error.startswith(f"Invalid secret_ref placement for sink 'csv': headers -> {_SECRET}; only credential-bearing fields")
    assert "written to output" not in error


@pytest.mark.parametrize(
    ("plugin", "declared_option", "naming_option"),
    [
        ("blob_csv_expand", "columns", "row_index_field"),
        # The naming option sorts first by name, so only the rule puts the declared option first.
        ("web_scrape", "text_separator", "content_field"),
    ],
)
def test_model_declared_refusals_precede_output_naming_refusals(plugin: str, declared_option: str, naming_option: str) -> None:
    """A transform's config-model declarations are reported before its output-naming options, whatever the authored order."""
    options = {naming_option: {"api_key": _MARKER}, declared_option: {"api_key": _MARKER}}

    error = _secret_ref_placement_error("transform", plugin, options)

    assert error is not None
    declared_path, naming_path = f"{declared_option}.api_key", f"{naming_option}.api_key"
    assert declared_path in error
    assert naming_path in error
    assert error.index(declared_path) < error.index(naming_path), error
