"""The Power Automate SAS probe projects a URL without admitting secret bytes."""

from __future__ import annotations

from copy import deepcopy
from typing import Any

import pytest

from elspeth.contracts.plugin_semantics import OutputSemanticDeclaration
from elspeth.contracts.security import SecretFingerprintError
from elspeth.core.config import ElspethSettings, SinkSettings, SourceSettings
from elspeth.core.secrets import SECRET_REF_VALIDATION_PLACEHOLDER, redact_secret_refs_for_validation
from elspeth.plugins.infrastructure.manager import get_shared_plugin_manager
from elspeth.plugins.infrastructure.power_automate import PowerAutomateProtocolError, validate_trigger_url
from elspeth.plugins.infrastructure.runtime_factory import instantiate_plugins_from_config
from elspeth.web.composer._producer_resolver import ProducerEntry
from elspeth.web.composer._semantic_validator import _instantiate_sink_consumer, _safe_output_semantics
from elspeth.web.composer._validation_probe import prepare_validation_probe_options
from elspeth.web.composer.state import (
    CompositionState,
    OutputSpec,
    PipelineMetadata,
    SourceSpec,
    ValidationProbeCache,
    _probe_sink_declarations,
)

ORIGIN = "https://flows.example.org"
MARKER = {"secret_ref": "FLOW_SAS_URL"}
STAND_IN = f"{ORIGIN}/elspeth-validation-probe?sig=validation-probe"


def _sink_options() -> dict[str, Any]:
    return {
        "auth": {"method": "sas_url", "trigger_url_secret": deepcopy(MARKER)},
        "allowed_origin": ORIGIN,
        "fields": ["record_id"],
        "schema": {"mode": "flexible", "fields": ["record_id: str"]},
    }


def _source_options() -> dict[str, Any]:
    return {
        "auth": {"method": "sas_url", "trigger_url_secret": deepcopy(MARKER)},
        "allowed_origin": ORIGIN,
        "schema": {"mode": "fixed", "fields": ["record_id: str"]},
    }


def test_stand_in_passes_the_real_trigger_url_validator() -> None:
    prepared = prepare_validation_probe_options(_sink_options(), plugin="power_automate")
    stand_in = prepared["auth"]["trigger_url_secret"]
    assert stand_in == STAND_IN
    assert validate_trigger_url(stand_in, allowed_origin=ORIGIN, sas=True) == stand_in


@pytest.mark.parametrize("component", ["sink", "source"])
def test_wired_sas_probe_constructs_and_plain_placeholder_is_refused(component: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "phase10-test-only-fingerprint-key")
    manager = get_shared_plugin_manager()
    authored = _sink_options() if component == "sink" else _source_options()
    prepared = prepare_validation_probe_options(authored, plugin="power_automate")
    before_fix = redact_secret_refs_for_validation(authored)
    if component == "source":
        prepared["on_validation_failure"] = "discard"
        before_fix["on_validation_failure"] = "discard"
        build = manager.create_source
    else:
        build = manager.create_sink
    assert authored["auth"]["trigger_url_secret"] == MARKER
    instance = build("power_automate", prepared)
    instance.close()
    with pytest.raises(PowerAutomateProtocolError, match="invalid_url"):
        validate_trigger_url(SECRET_REF_VALIDATION_PLACEHOLDER, allowed_origin=ORIGIN, sas=True)
    with pytest.raises(ValueError, match="invalid_url"):
        build("power_automate", before_fix)


@pytest.mark.parametrize(
    "origin",
    [
        pytest.param(None, id="missing"),
        pytest.param(7, id="non-string"),
        pytest.param("http://x", id="non-https"),
        pytest.param("https://h/p", id="path"),
    ],
)
def test_missing_or_invalid_authored_origin_keeps_placeholder(origin: object, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "phase10-test-only-fingerprint-key")
    valid = get_shared_plugin_manager().create_sink(
        "power_automate", prepare_validation_probe_options(_sink_options(), plugin="power_automate")
    )
    valid.close()
    options = _sink_options()
    if origin is None:
        del options["allowed_origin"]
    else:
        options["allowed_origin"] = origin
    prepared = prepare_validation_probe_options(options, plugin="power_automate")
    assert prepared["auth"]["trigger_url_secret"] == SECRET_REF_VALIDATION_PLACEHOLDER
    with pytest.raises(ValueError, match="invalid_configuration"):
        get_shared_plugin_manager().create_sink("power_automate", prepared)


@pytest.mark.parametrize(
    ("auth", "plugin", "expected"),
    [
        pytest.param(
            {"method": "sas_url", "trigger_url_secret": "https://flows.example.org/invoke?sig=real"},
            "power_automate",
            "https://flows.example.org/invoke?sig=real",
            id="sas-literal",
        ),
        pytest.param(
            {"method": "managed_identity", "trigger_url_secret": MARKER},
            "power_automate",
            SECRET_REF_VALIDATION_PLACEHOLDER,
            id="other-method",
        ),
        pytest.param(
            {"method": "sas_url", "trigger_url_secret": MARKER},
            "other_plugin",
            SECRET_REF_VALIDATION_PLACEHOLDER,
            id="other-plugin",
        ),
    ],
)
def test_stand_in_requires_sas_marker_and_plugin(auth: dict[str, Any], plugin: str, expected: str) -> None:
    options = {**_sink_options(), "auth": auth}
    prepared = prepare_validation_probe_options(options, plugin=plugin)
    assert prepared["auth"]["trigger_url_secret"] == expected


@pytest.mark.parametrize(
    ("url", "code"),
    [
        pytest.param(f"{ORIGIN}/invoke", "missing_signature", id="missing_signature"),
        pytest.param("https://other.example.org/invoke?sig=present", "origin_mismatch", id="origin_mismatch"),
    ],
)
def test_resolved_literal_url_still_gets_strict_runtime_validation(url: str, code: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "phase10-test-only-fingerprint-key")
    valid_options = _sink_options()
    valid_options["auth"]["trigger_url_secret"] = f"{ORIGIN}/invoke?sig=resolved"
    valid = get_shared_plugin_manager().create_sink("power_automate", valid_options)
    valid.close()
    options = _sink_options()
    options["auth"]["trigger_url_secret"] = url
    assert prepare_validation_probe_options(options, plugin="power_automate")["auth"]["trigger_url_secret"] == url
    with pytest.raises(PowerAutomateProtocolError, match=code):
        validate_trigger_url(url, allowed_origin=ORIGIN, sas=True)
    with pytest.raises(ValueError, match=code):
        get_shared_plugin_manager().create_sink("power_automate", options)


def test_database_secret_url_keeps_the_generic_probe_placeholder() -> None:
    options = {"url": {"secret_ref": "DATABASE_URL"}, "table": "records", "schema": {"mode": "observed"}}
    prepared = prepare_validation_probe_options(options, plugin="database")
    assert prepared["url"] == SECRET_REF_VALIDATION_PLACEHOLDER
    assert options["url"] == {"secret_ref": "DATABASE_URL"}


def test_semantic_source_and_sink_callers_construct_the_wired_nodes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "phase10-test-only-fingerprint-key")
    source = SourceSpec("power_automate", "rows", _source_options(), "discard")
    sink = OutputSpec("rows", "power_automate", _sink_options(), "discard")
    producer = ProducerEntry("source", "power_automate", source.options)
    with ValidationProbeCache() as cache:
        assert _safe_output_semantics(producer, {"source": source}, cache) == OutputSemanticDeclaration()
    instance = _instantiate_sink_consumer(sink)
    assert instance is not None
    instance.close()


def test_sink_declaration_probe_reads_required_fields_from_wired_sink(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "phase10-test-only-fingerprint-key")
    declaration = _probe_sink_declarations("power_automate", _sink_options())
    assert declaration.required == frozenset({"record_id"})


def _state(source_options: dict[str, Any], sink_options: dict[str, Any]) -> CompositionState:
    return CompositionState(
        source=SourceSpec("power_automate", "rows", source_options, "discard"),
        nodes=(),
        edges=(),
        outputs=(OutputSpec("rows", "power_automate", sink_options, "discard"),),
        metadata=PipelineMetadata(),
        version=1,
    )


@pytest.mark.parametrize("auth_method", ["sas_url", "service_principal"])
def test_keyless_composer_probe_abstains_like_draft_config(auth_method: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ELSPETH_FINGERPRINT_KEY", raising=False)
    monkeypatch.delenv("ELSPETH_ALLOW_RAW_SECRETS", raising=False)
    source_options = _source_options()
    sink_options = _sink_options()
    if auth_method == "service_principal":
        auth = {
            "method": "service_principal",
            "tenant_id": "tenant",
            "client_id": "client",
            "client_secret": {"secret_ref": "FLOW_CLIENT_SECRET"},
        }
        source_options.update(auth=deepcopy(auth), trigger_url=f"{ORIGIN}/read")
        sink_options.update(auth=deepcopy(auth), trigger_url=f"{ORIGIN}/write")
    source = SourceSpec("power_automate", "rows", source_options, "discard")
    sink = OutputSpec("rows", "power_automate", sink_options, "discard")
    producer = ProducerEntry("source", "power_automate", source.options)
    with ValidationProbeCache() as cache:
        assert _safe_output_semantics(producer, {"source": source}, cache) is None
    assert _instantiate_sink_consumer(sink) is None
    assert _probe_sink_declarations("power_automate", sink_options).required == frozenset()
    keyless_summary = _state(source_options, sink_options).validate()

    draft_source_options = deepcopy(source_options)
    draft_sink_options = deepcopy(sink_options)
    draft_source_options["allowed_origin"] = "http://invalid.example"
    draft_sink_options["allowed_origin"] = "http://invalid.example"
    draft_source = SourceSpec("power_automate", "rows", draft_source_options, "discard")
    draft_sink = OutputSpec("rows", "power_automate", draft_sink_options, "discard")
    draft_producer = ProducerEntry("source", "power_automate", draft_source.options)
    with ValidationProbeCache() as cache:
        assert _safe_output_semantics(draft_producer, {"source": draft_source}, cache) is None
    assert _instantiate_sink_consumer(draft_sink) is None
    assert _probe_sink_declarations("power_automate", draft_sink_options).required == frozenset()
    draft_summary = _state(draft_source_options, draft_sink_options).validate()
    assert [entry.error_code for entry in keyless_summary.warnings] == [entry.error_code for entry in draft_summary.warnings]
    assert not [entry for entry in keyless_summary.warnings if entry.error_code == "contract_probe_failed"]


@pytest.mark.parametrize("component", ["source", "sink"])
def test_runtime_construction_requires_fingerprint_key(component: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ELSPETH_FINGERPRINT_KEY", raising=False)
    monkeypatch.delenv("ELSPETH_ALLOW_RAW_SECRETS", raising=False)
    options = _source_options() if component == "source" else _sink_options()
    options["auth"]["trigger_url_secret"] = f"{ORIGIN}/invoke?sig=resolved"
    if component == "source":
        options["on_validation_failure"] = "discard"
        settings = ElspethSettings.model_construct(
            sources={"rows": SourceSettings(plugin="power_automate", on_success="output", options=options)}, sinks={}
        )
    else:
        settings = ElspethSettings.model_construct(
            sources={"rows": SourceSettings(plugin="null", on_success="output", options={})},
            sinks={"output": SinkSettings(plugin="power_automate", on_write_failure="discard", options=options)},
        )
    with pytest.raises(SecretFingerprintError):
        instantiate_plugins_from_config(settings, preflight_mode=True)
    monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "phase11-test-only-fingerprint-key")
    bundle = instantiate_plugins_from_config(settings, preflight_mode=True)
    for plugin in (*bundle.sources.values(), *bundle.sinks.values()):
        plugin.close()
