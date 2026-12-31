"""Two names of one mapping that a run would read as one name are refused, on every way settings are loaded."""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterator, Mapping
from pathlib import Path
from typing import Any, cast, get_args, get_origin
from unittest.mock import patch

import pytest
import yaml
from pydantic import BaseModel

from elspeth.config_loading import (
    load_nonlive_settings,
    load_nonlive_settings_from_config_dict,
    load_nonlive_settings_from_yaml_string,
    load_settings,
    load_settings_from_config_dict,
    load_settings_from_yaml_string,
)
from elspeth.core.config import ElspethSettings
from elspeth.core.dynaconf_normalization import lowercase_schema_keys

type Document = dict[str, Any]
type Load = Callable[[Document, Path], Any]

# The names are compared before the archive is looked at.
NO_ARCHIVE = cast(Any, None)


def _source(path: str) -> Document:
    return {"plugin": "csv", "on_success": "rows", "options": {"path": path}}


def _output(path: str) -> Document:
    return {"plugin": "json", "on_write_failure": "discard", "options": {"path": path}}


def _step(name: str) -> Document:
    return {"name": name, "plugin": "passthrough", "input": "rows", "on_success": "main", "on_error": "discard"}


def _document(**sections: Any) -> Document:
    base: Document = {"sources": {"orders": _source("one.csv")}, "transforms": [_step("step")], "sinks": {"main": _output("main.jsonl")}}
    return base | sections


def _text(document: Document) -> str:
    return yaml.safe_dump(document, sort_keys=False)


def _file(document: Document, folder: Path) -> Path:
    path = folder / "settings.yaml"
    path.write_text(_text(document), encoding="utf-8")
    return path


LOADERS: dict[str, Load] = {
    "file": lambda document, folder: load_settings(_file(document, folder)),
    "mapping": lambda document, folder: load_settings_from_config_dict(document),
    "text": lambda document, folder: load_settings_from_yaml_string(_text(document)),
}
ARCHIVE_LOADERS: dict[str, Load] = {
    "archive, file": lambda document, folder: load_nonlive_settings(_file(document, folder), archive=NO_ARCHIVE),
    "archive, mapping": lambda document, folder: load_nonlive_settings_from_config_dict(document, archive=NO_ARCHIVE),
    "archive, text": lambda document, folder: load_nonlive_settings_from_yaml_string(_text(document), archive=NO_ARCHIVE),
}

PAIRS = [
    pytest.param(
        _document(sources={"Orders": _source("one.csv"), "orders": _source("two.csv")}), "sources", ("Orders", "orders"), id="sources"
    ),
    pytest.param(_document(sinks={"main": _output("one"), "MAIN": _output("two")}), "sinks", ("main", "MAIN"), id="outputs"),
    pytest.param(_document(queues={"Rows": {}, "rows": {}}), "queues", ("Rows", "rows"), id="queues"),
    pytest.param(
        _document(rate_limit={"services": {"Search": {"requests_per_minute": 1}, "search": {"requests_per_minute": 9}}}),
        "rate_limit.services",
        ("Search", "search"),
        id="a section inside a section",
    ),
    pytest.param(
        _document(transforms=[_step("step"), _step("next") | {"On_Success": "other"}]),
        "transforms.1",
        ("on_success", "On_Success"),
        id="a setting of a step",
    ),
    pytest.param(
        _document(retry={"max_attempts": 5}, RETRY={"max_attempts": 9}), "settings", ("retry", "RETRY"), id="sections of the file"
    ),
]


def _refusal(place: str, names: tuple[str, str]) -> str:
    first, second = names
    return f"^{re.escape(f'{place}: {first!r} and {second!r} differ only in capitals; rename or remove one of them')}$"


@pytest.mark.parametrize("way", [*LOADERS, *ARCHIVE_LOADERS])
@pytest.mark.parametrize(("document", "place", "names"), PAIRS)
def test_two_spellings_of_one_name_are_refused(document: Document, place: str, names: tuple[str, str], way: str, tmp_path: Path) -> None:
    with pytest.raises(ValueError, match=_refusal(place, names)):
        (LOADERS | ARCHIVE_LOADERS)[way](document, tmp_path)


@pytest.mark.parametrize("way", LOADERS)
def test_names_that_differ_in_more_than_capitals_are_kept(way: str, tmp_path: Path) -> None:
    document = _document(sources={"Orders": _source("one.csv"), "orders_2": _source("two.csv")})
    settings = LOADERS[way](document, tmp_path)
    assert {name: source.options["path"] for name, source in settings.sources.items()} == {"orders": "one.csv", "orders_2": "two.csv"}


@pytest.mark.parametrize("way", LOADERS)
def test_options_that_differ_only_in_capitals_are_kept(way: str, tmp_path: Path) -> None:
    options = {"path": "one.csv", "columns": {"Name": "a", "name": "b", "NAME": "c"}, "Key": 1, "key": 2}
    settings = LOADERS[way](_document(sources={"orders": _source("one.csv") | {"options": options}}), tmp_path)
    assert settings.sources["orders"].options == options


OVERRIDES = {
    "ELSPETH_SOURCES__ORDERS__OPTIONS__PATH": "other.csv",
    "ELSPETH_SINKS__MAIN": '@json {"PLUGIN": "csv"}',
    "ELSPETH_RETRY__MAX_ATTEMPTS": "9",
}


@pytest.mark.parametrize("written", ["orders", "Orders", "ORDERS"])
def test_a_variable_in_capitals_replaces_the_value_of_the_file(written: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for name, value in OVERRIDES.items():
        monkeypatch.setenv(name, value)
    settings = load_settings(_file(_document(sources={written: _source("one.csv")}, retry={"max_attempts": 5}), tmp_path))
    assert {name: source.options["path"] for name, source in settings.sources.items()} == {"orders": "other.csv"}
    assert settings.sinks["main"].plugin == "csv"
    assert settings.retry.max_attempts == 9


@pytest.mark.parametrize(("document", "place", "names"), PAIRS)
def test_a_variable_does_not_hide_two_spellings_in_the_file(
    document: Document, place: str, names: tuple[str, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The names are compared as the file has them, in its order, whatever a variable replaces."""
    for name, value in {**OVERRIDES, "ELSPETH_SOURCES": '@json {"orders": {"plugin": "json"}}'}.items():
        monkeypatch.setenv(name, value)
    with pytest.raises(ValueError, match=_refusal(place, names)):
        load_settings(_file(document, tmp_path))


@pytest.mark.parametrize("names", [("schema", "SCHEMA"), ("SCHEMA", "schema")])
def test_the_schema_of_a_step_and_its_override_in_capitals_become_one(names: tuple[str, str]) -> None:
    parts = {"schema": {"mode": "fixed", "fields": ["a: str"]}, "SCHEMA": {"MODE": "flexible"}}
    step = {"options": {name: parts[name] for name in names}}
    assert lowercase_schema_keys({"transforms": [step]}) == {
        "transforms": [{"options": {"schema": {"mode": "flexible", "fields": ["a: str"]}}}]
    }


def test_variables_of_the_secrets_section_may_differ_in_capitals(tmp_path: Path) -> None:
    """They are names of environment variables, and that section is read before the settings are."""
    mapping = {"API_KEY": "one-secret", "api_key": "other-secret"}
    secrets = {"source": "keyvault", "vault_url": "https://example.vault.azure.net", "mapping": mapping}
    assert load_settings(_file(_document(secrets=secrets), tmp_path)).sinks["main"].plugin == "json"


PRIVATE = "private-value.csv"


@pytest.mark.parametrize(
    "names",
    [
        ("ELSPETH_SOURCES__Two", "ELSPETH_SOURCES__two"),
        ("ELSPETH_SOURCES__TWO__OPTIONS__PATH", "ELSPETH_SOURCES__two__options__PATH"),
        ("ELSPETH_SOURCES.two", "ELSPETH_SOURCES__TWO"),
        ("ELSPETH_SINKS__MAIN", "ELSPETH_SINKS__main"),
        ("ELSPETH_RETRY__MAX_ATTEMPTS", "ELSPETH_retry__max_attempts"),
        ("ELSPETH_RUN_MODE", "ELSPETH_run_mode"),
    ],
)
def test_two_variables_for_one_setting_are_refused(names: tuple[str, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for name in names:
        monkeypatch.setenv(name, PRIVATE)
    first, second = names
    sentence = f"The environment variables {first!r} and {second!r} name the same setting; remove one of them"
    with pytest.raises(ValueError, match=f"^{re.escape(sentence)}$"):
        load_settings(_file(_document(), tmp_path))


def test_variables_that_name_different_settings_are_all_used(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Parts of one source may be spelled differently, and columns may differ only in capitals."""
    variables = {
        "ELSPETH_SOURCES__TWO__PLUGIN": "csv",
        "ELSPETH_SOURCES__TWO__ON_SUCCESS": "rows",
        "ELSPETH_SOURCES__two__OPTIONS": '@json {"path": "two.csv"}',
        "ELSPETH_SOURCES__ORDERS__OPTIONS__columns__Name": "first",
        "ELSPETH_SOURCES__ORDERS__OPTIONS__columns__name": "second",
        "ELSPETH_SECRETS__MAPPING__KEY": "one",
        "ELSPETH_SECRETS__MAPPING__key": "other",
        "ELSPETH_NO_SETTING__KEY": "one",
        "ELSPETH_NO_SETTING__key": "other",
        "elspeth_RETRY__MAX_ATTEMPTS": "8",
        "ELSPETH_RETRY__MAX_ATTEMPTS": "9",
    }
    for name, value in variables.items():
        monkeypatch.setenv(name, value)
    orders = _source("one.csv") | {"options": {"path": "one.csv", "columns": {"Name": "a", "name": "b"}}}
    settings = load_settings(_file(_document(sources={"orders": orders}), tmp_path))
    assert settings.sources["two"].options == {"path": "two.csv"}
    assert settings.sources["orders"].options["columns"] == {"Name": "first", "name": "second"}
    assert settings.retry.max_attempts == 9


@pytest.mark.parametrize("form", ["@json ", "@merge "])
@pytest.mark.parametrize(
    ("section", "names"),
    [("sources", ("Two", "two")), ("sources", ("Orders", "orders")), ("sinks", ("MAIN", "main")), ("sinks", ("Main", "main"))],
    ids=["not in the file", "in the file", "outputs", "outputs, one in mixed case"],
)
def test_two_spellings_inside_one_variable_are_refused(
    section: str, names: tuple[str, str], form: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(f"ELSPETH_{section.upper()}", form + json.dumps({name: _source(PRIVATE) for name in names}))
    with pytest.raises(ValueError, match=_refusal(section, names)):
        load_settings(_file(_document(), tmp_path))


def test_two_spellings_below_the_name_of_a_variable_are_refused_with_their_place(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ELSPETH_SOURCES__ORDERS", '{On_Success="rows", on_success="other"}')
    with pytest.raises(ValueError, match=_refusal("sources.orders", ("On_Success", "on_success"))):
        load_settings(_file(_document(), tmp_path))


def test_the_value_of_a_variable_is_used_as_before(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    variables = {
        "ELSPETH_SOURCES": f"@json {json.dumps({'Two': _source('two.csv')})}",
        "ELSPETH_SOURCES__ORDERS__OPTIONS": '@merge {"columns": {"Name": "a", "name": "b"}}',
        "ELSPETH_SINKS__MAIN__OPTIONS__PATH": "@format {env[OUTPUT_NAME]}.jsonl",
        "ELSPETH_QUEUES": "@del",
        "ELSPETH_CHECKPOINT__ENABLED": "False",
        "OUTPUT_NAME": "other",
    }
    for name, value in variables.items():
        monkeypatch.setenv(name, value)
    settings = load_settings(_file(_document(queues={"waiting": {}}), tmp_path))
    assert settings.sources["two"].options == {"path": "two.csv"}
    assert settings.sources["orders"].options == {"path": "one.csv", "columns": {"Name": "a", "name": "b"}}
    assert settings.sinks["main"].options["path"] == "other.jsonl"
    assert (settings.queues, settings.checkpoint.enabled) == ({}, False)


def test_a_variable_that_cannot_be_read_keeps_its_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ELSPETH_SOURCES", f'@json {{"{PRIVATE}": ')
    with pytest.raises(json.JSONDecodeError) as refused:
        load_settings(_file(_document(), tmp_path))
    assert PRIVATE not in str(refused.value)


def test_a_variable_may_hold_secrets_that_differ_in_capitals(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ELSPETH_SECRETS", '@json {"mapping": {"API_KEY": "one-secret", "api_key": "other-secret"}}')
    assert load_settings(_file(_document(), tmp_path)).sinks["main"].plugin == "json"


def test_a_file_for_an_archive_may_hold_secrets_that_differ_in_capitals(tmp_path: Path) -> None:
    class Reached(Exception):
        pass

    path = _file(_document(secrets={"mapping": {"API_KEY": "one-secret", "api_key": "other-secret"}}), tmp_path)
    reader = "elspeth.plugins.infrastructure.power_automate_nonlive.project_power_automate_nonlive"
    with patch(reader, autospec=True, side_effect=Reached) as project, pytest.raises(Reached):
        load_nonlive_settings(path, archive=NO_ARCHIVE)
    assert set(project.call_args.args[0]) == {"sources", "transforms", "sinks"}


def test_the_same_name_twice_is_named_by_its_line_without_its_value(tmp_path: Path) -> None:
    path = _file(_document(), tmp_path)
    path.write_text(path.read_text() + "retry: {max_attempts: 5}\nretry: {max_attempts: 9}\n")
    line = len(path.read_text().splitlines())
    with pytest.raises(yaml.YAMLError) as caught:
        load_settings(path)
    assert str(caught.value) == f"{path}: repeated key 'retry' on line {line}. Rename or remove it."


def test_duplicate_found_only_by_settings_scalar_rules_still_omits_values(tmp_path: Path) -> None:
    # The settings reader understands 0o10 as octal. PyYAML reads it as text.
    path = _file(_document(), tmp_path)
    path.write_text(path.read_text() + "queues:\n  0o10: first\n  8: second\n")
    line = len(path.read_text().splitlines())
    sentence = f"settings.yaml: the key in line {line} stands twice in its section; rename or remove one of them"
    with pytest.raises(ValueError, match=f"^{re.escape(sentence)}$"):
        load_settings(path)


# Every mapping of the settings whose keys the user chooses. A run writes the names of the first set in lower case.
COMPARED = {
    "sources",
    "sinks",
    "queues",
    "llm_profiles",  # An alias must be written in lower case.
    "rate_limit.services",  # Names our plugins give their services, all in lower case.
    "collection_probes[].provider_config",  # Settings of our own code; no provider ships.
}
# These may hold names from elsewhere, such as columns and headers, and stay as they are written.
KEPT = {
    "sources.*.options",
    "sinks.*.options",
    "transforms[].options",
    "gates[].routes",
    "coalesce[].branches",
    "row_unions[].branches",
    "collectors[].options",
    "aggregations[].options",
    "telemetry.exporters[].options",
}


def _mappings(annotation: Any, path: str) -> Iterator[str]:
    origin, inner = get_origin(annotation), get_args(annotation)
    if origin in (dict, Mapping):
        yield path
        path += ".*"
    elif origin in (list, tuple):
        path += "[]"
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        for name, field in annotation.model_fields.items():
            yield from _mappings(field.annotation, f"{path}.{name}".lstrip("."))
    for part in inner:
        yield from _mappings(part, path)


def test_every_mapping_of_the_settings_is_judged() -> None:
    assert set(_mappings(ElspethSettings, "")) == COMPARED | KEPT


def _at(path: str, value: Document) -> Document:
    node: Any = value
    for part in reversed(path.split(".")):
        key = "one" if part == "*" else part.removesuffix("[]")
        node = {key: [node] if part.endswith("[]") else node}
    return cast(Document, node)


@pytest.mark.parametrize("path", sorted(COMPARED))
def test_the_names_of_a_compared_mapping_are_refused(path: str) -> None:
    with pytest.raises(ValueError, match="'name' and 'NAME' differ only in capitals"):
        lowercase_schema_keys(_at(path, {"name": {}, "NAME": {}}))


@pytest.mark.parametrize("path", sorted(KEPT))
def test_the_names_of_a_kept_mapping_stay(path: str) -> None:
    document = _at(path, {"name": "one", "Name": "two", "NAME": "three"})
    assert lowercase_schema_keys(document) == document
