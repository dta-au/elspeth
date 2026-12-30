"""Offline Power Automate construction admits identity before credential effects."""

from copy import deepcopy
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from pydantic_core import PydanticCustomError
from structlog.testing import capture_logs

from elspeth.contracts.enums import RunMode
from elspeth.core.canonical import stable_hash
from elspeth.plugins.infrastructure.power_automate import SAMPLE_CONNECTION_VALUES
from tests.fixtures.deployment_options import POWER_AUTOMATE_OPTIONS


def _safe_options():
    return {
        "auth": {"method": "sas_url", "trigger_url_secret_fingerprint": "a" * 64},
        "allowed_origin": "https://example.com",
        "schema": {"mode": "observed"},
        "on_validation_failure": "discard",
    }


def _archive():
    from elspeth.plugins.infrastructure.power_automate_nonlive import (
        ArchivedPowerAutomateOptions,
        ArchivedPowerAutomateSourceConfig,
        PowerAutomateArchive,
    )

    options = _safe_options()
    source = ArchivedPowerAutomateOptions(
        "source", "input", "old-run", options, stable_hash(options), ArchivedPowerAutomateSourceConfig.model_validate(options)
    )
    return PowerAutomateArchive("old-run", {"sources": {"input": {"plugin": "power_automate", "options": options}}}, {"input": source}, {})


def _raw():
    options = _safe_options()
    options["auth"] = {"method": "sas_url", "trigger_url_secret": "${UNSET_FLOW}"}
    return {"run_mode": "replay", "replay_from": "old-run", "sources": {"input": {"plugin": "power_automate", "options": options}}}


def test_projects_before_env_resolution(monkeypatch):
    from elspeth.plugins.infrastructure.power_automate_nonlive import project_power_automate_nonlive

    monkeypatch.delenv("UNSET_FLOW", raising=False)
    raw = _raw()
    projected, context = project_power_automate_nonlive(raw, _archive())
    assert projected["sources"]["input"]["options"] == _safe_options()
    assert raw == _raw()
    assert context.mode is RunMode.REPLAY
    assert context.source_credentials == {}


@pytest.mark.parametrize("credential", ["literal", "${UNSET_FLOW:-default}", "prefix${UNSET_FLOW}"])
def test_refuses_nonexact_secret_locator(credential):
    from elspeth.plugins.infrastructure.power_automate_nonlive import project_power_automate_nonlive

    raw = _raw()
    raw["sources"]["input"]["options"]["auth"]["trigger_url_secret"] = credential
    with pytest.raises(ValueError, match="credential_locator"):
        project_power_automate_nonlive(raw, _archive())


def test_effective_defaults_preserve_archived_authored_shape():
    from elspeth.plugins.infrastructure.power_automate_nonlive import project_power_automate_nonlive

    raw = _raw()
    raw["sources"]["input"]["options"]["page_size"] = 100
    projected, _ = project_power_automate_nonlive(raw, _archive())
    assert "page_size" not in projected["sources"]["input"]["options"]


@pytest.mark.parametrize(
    "change",
    [
        {"page_size": 7},
        {"max_pages": 7},
        {"max_rows": 7},
        {"timeout_seconds": 50},
        {"max_request_body_bytes": 2048},
        {"max_response_body_bytes": 2048},
        {"snapshot_for_resume": True},
        {"snapshot_id": "different"},
        {"query": {"region": "changed"}},
        {"allowed_origin": "https://example.org"},
        {"field_mapping": {"id": "record_id"}},
        {"on_validation_failure": "quarantine"},
        {"schema": {"mode": "flexible", "fields": ["id: str"]}},
    ],
)
def test_nonsecret_drift_refused(change):
    from elspeth.plugins.infrastructure.power_automate_nonlive import project_power_automate_nonlive

    raw = _raw()
    raw["sources"]["input"]["options"].update(change)
    with pytest.raises(ValueError, match="options_differ"):
        project_power_automate_nonlive(raw, _archive())


def test_verify_defers_only_source_credential(monkeypatch):
    from elspeth.plugins.infrastructure.power_automate_nonlive import project_power_automate_nonlive

    monkeypatch.delenv("UNSET_FLOW", raising=False)
    raw = _raw()
    raw["run_mode"] = "verify"
    _, context = project_power_automate_nonlive(raw, _archive())
    assert context.source_credentials["input"].env_name == "UNSET_FLOW"


@pytest.mark.parametrize("heading", ["Service principal", "User-assigned managed identity"])
@pytest.mark.parametrize("mode", [RunMode.REPLAY, RunMode.VERIFY])
def test_documented_live_oauth_options_require_literal_nonlive_endpoint(monkeypatch, tmp_path, heading, mode):
    import yaml

    from elspeth.config_loading import load_nonlive_settings, load_settings
    from elspeth.core.config import resolve_config
    from elspeth.plugins.infrastructure.power_automate_nonlive import (
        ArchivedPowerAutomateOptions,
        ArchivedPowerAutomateSourceConfig,
        PowerAutomateArchive,
    )

    reference = (Path(__file__).parents[3] / "docs/reference/power-automate.md").read_text(encoding="utf-8")
    section = reference.split(f"### {heading}\n", 1)[1].split("\n### ", 1)[0]
    fragment = yaml.safe_load(section.split("```yaml\n", 1)[1].split("```", 1)[0])
    monkeypatch.setenv("POWER_AUTOMATE_OAUTH_TRIGGER_URL", POWER_AUTOMATE_OPTIONS["trigger_url"])
    monkeypatch.setenv("POWER_AUTOMATE_ALLOWED_ORIGIN", POWER_AUTOMATE_OPTIONS["allowed_origin"])
    monkeypatch.setenv("POWER_AUTOMATE_CLIENT_SECRET", "synthetic-credential")
    monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "test-hmac-key")
    options = {**fragment, "on_validation_failure": "discard", "schema": {"mode": "observed"}, "snapshot_id": "snapshot"}
    document = {
        "sources": {"input": {"plugin": "power_automate", "options": options, "on_success": "output"}},
        "sinks": {
            "output": {"plugin": "json", "on_write_failure": "discard", "options": {"path": "results.json", "schema": {"mode": "observed"}}}
        },
        "concurrency": {"max_workers": 1},
    }
    path = tmp_path / "settings.yaml"
    path.write_text(yaml.safe_dump(document))
    recorded = resolve_config(load_settings(path))
    safe = recorded["sources"]["input"]["options"]
    assert safe["trigger_url"] == POWER_AUTOMATE_OPTIONS["trigger_url"]
    assert safe["allowed_origin"] == POWER_AUTOMATE_OPTIONS["allowed_origin"]
    source = ArchivedPowerAutomateOptions(
        "source", "input", "old-run", safe, stable_hash(safe), ArchivedPowerAutomateSourceConfig.model_validate(safe)
    )
    archive = PowerAutomateArchive("old-run", recorded, {"input": source}, {})

    document.update(run_mode=mode.value, replay_from="old-run")
    path.write_text(yaml.safe_dump(document))
    with pytest.raises(ValueError, match="power_automate_options_invalid"):
        load_nonlive_settings(path, archive=archive)

    options.update(POWER_AUTOMATE_OPTIONS)
    monkeypatch.delenv("POWER_AUTOMATE_CLIENT_SECRET")
    path.write_text(yaml.safe_dump(document))
    loaded = load_nonlive_settings(path, archive=archive)
    assert loaded.settings.sources["input"].options == safe
    credentials = loaded.power_automate_nonlive.source_credentials
    if heading == "Service principal" and mode is RunMode.VERIFY:
        assert credentials["input"].env_name == "POWER_AUTOMATE_CLIENT_SECRET"
    else:
        assert not credentials


@pytest.mark.parametrize("value", sorted(SAMPLE_CONNECTION_VALUES), ids=["first", "second"])
def test_deployment_options_by_mode(value):
    from elspeth.plugins.infrastructure.power_automate_nonlive import (
        ArchivedPowerAutomateOptions,
        ArchivedPowerAutomateSinkConfig,
        ArchivedPowerAutomateSourceConfig,
        PowerAutomateArchive,
        project_power_automate_nonlive,
    )

    endpoint = {
        "auth": {"method": "managed_identity", "client_id": "fake-user-client"},
        "trigger_url": value,
        "allowed_origin": urlsplit(value)._replace(path="").geturl(),
    }
    output = {**endpoint, "fields": ["id"], "schema": {"mode": "flexible", "fields": ["id: str"]}}
    sink = ArchivedPowerAutomateOptions(
        "sink", "output", "old-run", output, stable_hash(output), ArchivedPowerAutomateSinkConfig.model_validate(output)
    )

    def project(mode, options):
        source = ArchivedPowerAutomateOptions(
            "source", "input", "old-run", options, stable_hash(options), ArchivedPowerAutomateSourceConfig.model_validate(options)
        )
        settings = {
            "sources": {"input": {"plugin": "power_automate", "options": options}},
            "sinks": {"output": {"plugin": "power_automate", "options": output}},
        }
        archive = PowerAutomateArchive("old-run", settings, {"input": source}, {"output": sink})
        return project_power_automate_nonlive({**settings, "run_mode": mode, "replay_from": "old-run"}, archive)

    options = {**_safe_options(), **endpoint}
    _, replay = project("replay", options)
    assert replay.sources["input"].safe_options == options
    _, verify = project("verify", {**options, **POWER_AUTOMATE_OPTIONS})
    assert verify.sinks["output"] == sink
    with pytest.raises(PydanticCustomError) as refusal:
        project("verify", options)
    assert refusal.value.type == "unfilled_placeholder_option"
    assert str(refusal.value) == "trigger_url requires a deployment value"


def test_archived_auth_refuses_live_secret():
    from elspeth.plugins.infrastructure.power_automate_nonlive import ArchivedPowerAutomateSourceConfig

    options = deepcopy(_safe_options())
    options["auth"] = {"method": "sas_url", "trigger_url_secret": "raw"}
    with pytest.raises(ValueError):
        ArchivedPowerAutomateSourceConfig.model_validate(options)


def test_deferred_credential_checks_hmac_without_exception_context(monkeypatch):
    from elspeth.contracts.security import secret_fingerprint
    from elspeth.plugins.infrastructure.power_automate_nonlive import DeferredPowerAutomateCredential

    monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "test-hmac-key")
    credential = DeferredPowerAutomateCredential("VERIFY_FLOW", secret_fingerprint("expected-value"))
    monkeypatch.setenv("VERIFY_FLOW", "expected-value")
    with capture_logs() as successful_logs:
        assert credential.resolve().get_secret_value() == "expected-value"
    assert successful_logs == [
        {
            "event": "secret_access",
            "log_level": "info",
            "occurrence_kind": "power_automate_verify",
            "outcome": "success",
            "principal_id": None,
            "secret_name": "VERIFY_FLOW",
        }
    ]
    monkeypatch.setenv("VERIFY_FLOW", "different-sensitive-value")
    with capture_logs() as failed_logs, pytest.raises(ValueError, match="credential_refused") as failure:
        credential.resolve()
    assert failure.value.__context__ is None
    assert "different-sensitive-value" not in str(failure.value)
    assert failed_logs == [
        {
            "event": "secret_access",
            "log_level": "info",
            "occurrence_kind": "power_automate_verify",
            "outcome": "failure",
            "principal_id": None,
            "secret_name": "VERIFY_FLOW",
        }
    ]
    monkeypatch.delenv("VERIFY_FLOW")
    with pytest.raises(ValueError, match="credential_refused") as missing:
        credential.resolve()
    assert missing.value.__context__ is None


def test_verify_sink_has_no_deferred_credentials():
    from elspeth.plugins.infrastructure.power_automate_nonlive import (
        ArchivedPowerAutomateOptions,
        ArchivedPowerAutomateSinkConfig,
        PowerAutomateArchive,
        project_power_automate_nonlive,
    )

    base = _archive()
    options = {
        "auth": {"method": "sas_url", "trigger_url_secret_fingerprint": "b" * 64},
        "allowed_origin": "https://example.com",
        "fields": ["id"],
        "schema": {"mode": "flexible", "fields": ["id: str"]},
    }
    sink = ArchivedPowerAutomateOptions(
        "sink", "output", "old-run", options, stable_hash(options), ArchivedPowerAutomateSinkConfig.model_validate(options)
    )
    archive = PowerAutomateArchive("old-run", base.settings, base.sources, {"output": sink})
    raw = _raw()
    raw["run_mode"] = "verify"
    sink_options = deepcopy(options)
    sink_options["auth"] = {"method": "sas_url", "trigger_url_secret": "${UNUSED_SINK}"}
    raw["sinks"] = {"output": {"plugin": "power_automate", "options": sink_options}}
    _, context = project_power_automate_nonlive(raw, archive)
    assert set(context.source_credentials) == {"input"}
    assert "output" not in context.source_credentials


@pytest.mark.parametrize("loader", ["dict", "yaml", "file"])
def test_standard_loader_requires_archive_before_env_expansion(monkeypatch, tmp_path, loader):
    import yaml

    import elspeth.config_loading as loading

    def forbidden(_):
        raise AssertionError("env expansion reached")

    monkeypatch.setattr(loading, "_expand_env_vars", forbidden)
    raw = _raw()
    with pytest.raises(ValueError, match="requires admitted archive context"):
        if loader == "dict":
            loading.load_settings_from_config_dict(raw, expand_env_vars=True)
        elif loader == "yaml":
            loading.load_settings_from_yaml_string(yaml.safe_dump(raw), expand_env_vars=True)
        else:
            path = tmp_path / "settings.yaml"
            path.write_text(yaml.safe_dump(raw))
            loading.load_settings(path)
