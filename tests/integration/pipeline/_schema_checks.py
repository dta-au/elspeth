"""Exercise editing and the full preflight graph independently."""

import sqlite3
from concurrent.futures import ThreadPoolExecutor

from elspeth.cli import bootstrap_and_run
from elspeth.cli_helpers import instantiate_plugins_from_config
from elspeth.config_loading import load_settings_from_yaml_string
from elspeth.core.dag import GraphValidationError
from elspeth.web.execution.preflight import build_runtime_graph
from tests.integration.pipeline.test_composer_runtime_agreement_fan_in_walk import _composer, _dump

OBS = {"mode": "observed"}


def schema(*fields, mode="fixed"):
    return {"mode": mode, "fields": list(fields)}


def source(path, fields, target="rows", reject="discard"):
    return {
        "plugin": "csv",
        "on_success": target,
        "options": {"path": str(path / "in.csv"), "schema": fields, "on_validation_failure": reject},
    }


def sink(path, name, fields=OBS, fallback="discard"):
    return {
        "plugin": "json",
        "on_write_failure": fallback,
        "options": {"path": str(path / (name + ".jsonl")), "format": "jsonl", "schema": fields},
    }


def transform(plugin, *, name="a", start="rows", end="main", error="discard", **options):
    return {"name": name, "plugin": plugin, "input": start, "on_success": end, "on_error": error, "options": {"schema": OBS, **options}}


def graph_error(document):
    settings = load_settings_from_yaml_string(document)
    try:
        bundle = instantiate_plugins_from_config(settings, preflight_mode=True)
        graph = build_runtime_graph(settings, bundle)
        graph.validate()
        graph.validate_edge_compatibility()
    except GraphValidationError as exc:
        return exc
    return None


def judge(data, code=None, *, component="sink"):
    document = _dump(data)
    composer = _composer(document)
    error = graph_error(document)
    if code is None:
        assert composer.is_valid and not composer.errors, composer.errors
        assert error is None, error
    else:
        assert not composer.is_valid and {e.error_code for e in composer.errors} == {code}, composer.errors
        assert error is not None and error.component_type == component, error
    return error


def execute(tmp_path, data):
    config = tmp_path / "settings.yaml"
    db = tmp_path / "audit.db"
    config.write_text(_dump(dict(data, landscape={"url": f"sqlite:///{db}"}, payload_store={"base_path": str(tmp_path / "payloads")})))
    with ThreadPoolExecutor(max_workers=1) as executor:
        executor.submit(bootstrap_and_run, config).result()
    with sqlite3.connect(f"file:{db}?mode=ro", uri=True) as conn:
        rows = conn.execute("select outcome,path,sink_name from token_outcomes where completed=1").fetchall()
    return rows
