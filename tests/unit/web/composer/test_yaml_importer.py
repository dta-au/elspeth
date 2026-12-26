from __future__ import annotations

import json
import re
from collections.abc import Mapping
from datetime import UTC, date, datetime
from pathlib import Path

import pytest
import yaml

from elspeth.config_loading import load_settings_from_yaml_string
from elspeth.contracts.hashing import canonical_json
from elspeth.core.config import ElspethSettings, PayloadStoreSettings, SourceSettings
from elspeth.web.composer.state import CompositionState, NodeSpec, OutputSpec, PipelineMetadata, SourceSpec, queue_node_contract_error
from elspeth.web.composer.yaml_generator import generate_public_yaml, generate_yaml
from elspeth.web.composer.yaml_importer import (
    _PIPELINE_SECTION_KEYS,
    MAX_RUNTIME_YAML_IMPORT_CHARS,
    RuntimeYamlImportError,
    _collector_nodes_from_runtime_lists,
    _finite_positive_timeout,
    _nodes_from_runtime_list,
    _optional_str,
    _outputs_from_runtime_sinks,
    _queues_from_runtime_mapping,
    _reject_non_string_mapping_keys,
    _reject_unimportable_sections,
    _reject_yaml_aliases,
    _require_mapping,
    _require_nonblank_str,
    _require_sequence,
    _require_str,
    _route_label,
    _row_union_branches,
    _source_from_runtime_entry,
    _string_mapping,
    _string_tuple,
    composition_state_from_runtime_yaml,
)
from elspeth.web.execution.preflight import resolve_runtime_yaml_paths

_REPO_ROOT = Path(__file__).resolve().parents[4]


@pytest.mark.parametrize("value", [{1: "bad"}, {"nested": [{2: "bad"}]}, ({"nested": {3: "bad"}},)])
def test_reject_non_string_mapping_keys_rejects_nested_non_string_keys(value: object) -> None:
    with pytest.raises(RuntimeYamlImportError, match="non-string mapping key"):
        _reject_non_string_mapping_keys(value, "options")


@pytest.mark.parametrize(
    ("value", "message"),
    [
        ({1: "bad"}, r"^options contains non-string mapping key 1$"),
        ({"start": date(2024, 1, 2)}, r"^options\.start must be a JSON value, got date$"),
        ({"at": datetime(2024, 1, 2, 3, 4, 5, tzinfo=UTC)}, r"^options\.at must be a JSON value, got datetime$"),
        ({"blob": b"hello"}, r"^options\.blob must be a JSON value, got bytes$"),
        ({"blob": bytearray(b"hello")}, r"^options\.blob must be a JSON value, got bytearray$"),
        ({"tags": {"a", "b"}}, r"^options\.tags must be a JSON value, got set$"),
        ({"ratio": float("nan")}, r"^options\.ratio must be a JSON value, got float$"),
        ({"ratio": float("-inf")}, r"^options\.ratio must be a JSON value, got float$"),
        ({"nested": [1, {"when": date(2024, 1, 2)}]}, r"^options\.nested\[1\]\.when must be a JSON value, got date$"),
    ],
)
def test_reject_non_string_mapping_keys_rejects_non_json_keys_and_values(value: object, message: str) -> None:
    with pytest.raises(RuntimeYamlImportError, match=message):
        _reject_non_string_mapping_keys(value, "options")


def test_reject_non_string_mapping_keys_admits_json_values() -> None:
    """Control: every JSON value shape passes, including tuples SafeLoader never builds."""
    _reject_non_string_mapping_keys(
        {"s": "x", "i": -3, "f": 1.5, "b": False, "n": None, "l": [1, [2.0, {"k": "v"}]], "t": ("a",)},
        "options",
    )


@pytest.mark.parametrize(
    ("yaml_value", "type_name"),
    [("2024-01-02", "date"), ("!!binary aGVsbG8=", "bytes"), (".nan", "float"), ("!!set {a: null}", "set")],
)
def test_runtime_yaml_import_refuses_non_json_option_values(yaml_value: str, type_name: str) -> None:
    doc = f"""
sources:
  source:
    plugin: csv
    on_success: main
    options:
      note: {yaml_value}
sinks:
  main:
    plugin: csv
    on_write_failure: discard
"""
    with pytest.raises(RuntimeYamlImportError, match=rf"^sources\.source\.options\.note must be a JSON value, got {type_name}$"):
        composition_state_from_runtime_yaml(doc)


def test_require_str_rejects_non_string_value() -> None:
    with pytest.raises(RuntimeYamlImportError, match=r"sources\.s\.plugin must be a non-empty string"):
        _require_str({"plugin": 7}, "plugin", "sources.s")


def test_require_mapping_rejects_non_mapping_value() -> None:
    with pytest.raises(RuntimeYamlImportError, match=r"sources must be a mapping, got list"):
        _require_mapping([], "sources")


def test_require_sequence_rejects_string_value() -> None:
    with pytest.raises(RuntimeYamlImportError, match=r"transforms must be a list, got str"):
        _require_sequence("not-a-list", "transforms")


def test_optional_str_rejects_non_string_value() -> None:
    with pytest.raises(RuntimeYamlImportError, match=r"on_error must be a string when provided"):
        _optional_str({"on_error": 7}, "on_error")


def test_route_label_rejects_empty_label() -> None:
    with pytest.raises(RuntimeYamlImportError, match=r"route labels must be non-empty strings"):
        _route_label("")


def test_string_mapping_rejects_non_string_value() -> None:
    with pytest.raises(RuntimeYamlImportError, match=r"routes\.a must be a non-empty string"):
        _string_mapping({"a": 7}, "routes")


def test_string_mapping_rejects_post_normalization_key_collision() -> None:
    """YAML ``true`` and quoted ``'true'`` cannot overwrite one another."""
    with pytest.raises(RuntimeYamlImportError, match="duplicate normalized key 'true'"):
        _string_mapping({True: "first", "true": "second"}, "routes")


def test_string_tuple_rejects_non_string_item() -> None:
    with pytest.raises(RuntimeYamlImportError, match=r"branches\[0\] must be a non-empty string"):
        _string_tuple([7], "branches")


def test_reject_yaml_aliases_rejects_alias_event() -> None:
    with pytest.raises(yaml.composer.ComposerError, match=r"aliases are not permitted"):
        _reject_yaml_aliases("base: &a {x: 1}\nother: *a\n")


def test_collector_nodes_rejects_non_sequence_collectors_section() -> None:
    with pytest.raises(RuntimeYamlImportError, match=r"collectors must be a list, got str"):
        _collector_nodes_from_runtime_lists("not-a-list", None)


def test_require_nonblank_str_rejects_whitespace_only_value() -> None:
    """Trust-boundary test_ref: a name made only of whitespace is not a name.

    ``_require_str`` accepts it (it is a non-empty string); the nonblank
    variant exists precisely because the sections that route on identity —
    row_unions, collectors, scopes — cannot bind ``"   "`` to anything.
    """
    with pytest.raises(RuntimeYamlImportError, match=r"row_unions\[0\]\.name must be a non-empty string"):
        _require_nonblank_str({"name": "   "}, "name", "row_unions[0]")


def test_finite_positive_timeout_rejects_non_numeric_value() -> None:
    """Trust-boundary test_ref: a non-numeric timeout is refused, not coerced."""
    with pytest.raises(RuntimeYamlImportError, match=r"coalesce\[0\]\.timeout_seconds must be a finite positive number"):
        _finite_positive_timeout({"timeout_seconds": "soon"}, "coalesce[0]")


def test_row_union_branches_rejects_non_string_branch_entry() -> None:
    """Trust-boundary test_ref: a branch list entry that is not a name is refused."""
    with pytest.raises(RuntimeYamlImportError, match=r"row_unions\[0\]\.branches\[0\] must be a non-empty string"):
        _row_union_branches([7, "right"], "row_unions[0].branches")


def test_reject_unimportable_sections_refuses_a_declined_section_by_name() -> None:
    """Trust-boundary test_ref: every rejected key category is named together."""
    with pytest.raises(RuntimeYamlImportError) as exc_info:
        _reject_unimportable_sections(
            {
                "transforms": [],
                "commencement_gates": [{"plugin": "corpus"}],
                "commencment_gates": [],
                None: "not a string key",
            }
        )

    detail = str(exc_info.value)
    assert "None (NoneType)" in detail
    assert "commencment_gates" in detail
    assert "commencement_gates" in detail


def test_reject_unimportable_sections_refuses_unknown_top_level_key_by_name() -> None:
    """A settings typo must fail before state construction can erase it."""
    with pytest.raises(RuntimeYamlImportError) as exc_info:
        _reject_unimportable_sections({"transforms": [], "commencment_gates": []})

    assert str(exc_info.value) == (
        "pipeline YAML contains top-level content the composer cannot import: "
        "unknown keys ['commencment_gates']. Importing would silently discard or override it."
    )


def test_reject_unimportable_sections_sorts_multiple_unknown_keys_deterministically() -> None:
    """Diagnostic order follows key names, never YAML insertion order."""
    errors = []
    for doc in (
        {"sources": {}, "zeta_setting": 1, "alpha_setting": 2},
        {"sources": {}, "alpha_setting": 2, "zeta_setting": 1},
    ):
        with pytest.raises(RuntimeYamlImportError) as exc_info:
            _reject_unimportable_sections(doc)
        errors.append(str(exc_info.value))

    assert (
        errors
        == [
            "pipeline YAML contains top-level content the composer cannot import: "
            "unknown keys ['alpha_setting', 'zeta_setting']. Importing would silently discard or override it."
        ]
        * 2
    )


def test_reject_unimportable_sections_refuses_non_string_top_level_keys() -> None:
    """YAML scalar keys cannot bypass the closed top-level vocabulary."""
    with pytest.raises(RuntimeYamlImportError) as exc_info:
        _reject_unimportable_sections({"sources": {}, None: 1, 7: 2})

    assert str(exc_info.value) == (
        "pipeline YAML contains top-level content the composer cannot import: "
        "non-string keys ['7 (int)', 'None (NoneType)']. Importing would silently discard or override it."
    )


def test_composition_state_from_runtime_yaml_names_unknown_only_mapping_keys() -> None:
    """The pipeline-shape guard must not replace the more useful key diagnosis."""
    with pytest.raises(RuntimeYamlImportError) as exc_info:
        composition_state_from_runtime_yaml("zeta_setting: 1\nalpha_setting: 2\n")

    assert str(exc_info.value) == (
        "pipeline YAML contains top-level content the composer cannot import: "
        "unknown keys ['alpha_setting', 'zeta_setting']. Importing would silently discard or override it."
    )


def test_reject_unimportable_sections_accepts_known_pipeline_sections() -> None:
    """The closed vocabulary must not reject any section the importer reads."""
    _reject_unimportable_sections(dict.fromkeys(_PIPELINE_SECTION_KEYS))


@pytest.mark.parametrize(
    "metadata_yaml",
    [
        "metadata: authored-name\n",
        "metadata:\n  name: Imported pipeline\n  description: Lost on export\n",
        "metadata:\n  name: Imported pipeline\n  owner: also-lost\n",
    ],
)
def test_composition_state_from_runtime_yaml_rejects_metadata_that_export_cannot_preserve(metadata_yaml: str) -> None:
    """Valid, malformed, and extended metadata all lack runtime authority."""
    with pytest.raises(RuntimeYamlImportError, match="metadata"):
        composition_state_from_runtime_yaml(_minimal_pipeline_doc() + metadata_yaml)


def test_composition_state_from_runtime_yaml_rejects_deleted_singular_source_surface() -> None:
    """ADR-025 deleted ``source:`` rather than retaining a compatibility shim."""
    with pytest.raises(RuntimeYamlImportError, match=r"source.*ADR-025"):
        composition_state_from_runtime_yaml(
            "source:\n  plugin: csv\n  on_success: out\n  options: {}\nsinks:\n  out:\n    plugin: json\n    on_write_failure: discard\n"
        )


def test_composition_state_from_runtime_yaml_rejects_source_alias_coexistence() -> None:
    """Singular and plural source forms cannot compete by parser precedence."""
    doc = _minimal_pipeline_doc().replace(
        "sources:\n",
        "source:\n  plugin: csv\n  on_success: out\n  options: {}\nsources:\n",
        1,
    )

    with pytest.raises(RuntimeYamlImportError, match=r"conflicting keys \['source', 'sources'\]"):
        composition_state_from_runtime_yaml(doc)


@pytest.mark.parametrize(
    "duplicate_kind",
    ["top-level", "nested"],
)
def test_composition_state_from_runtime_yaml_rejects_duplicate_mapping_keys(duplicate_kind: str) -> None:
    """Duplicate keys at any mapping depth are loss, never last-value-wins."""
    doc = _minimal_pipeline_doc()
    if duplicate_kind == "top-level":
        doc += "sources: {}\n"
    else:
        doc = doc.replace("      schema:\n", "      schema:\n        mode: fixed\n      schema:\n", 1)

    with pytest.raises(RuntimeYamlImportError, match="duplicate YAML mapping key"):
        composition_state_from_runtime_yaml(doc)


@pytest.mark.parametrize(
    ("section_yaml", "expected_path"),
    [
        ("", "sources.primary.on_succes"),
        (
            "transforms:\n"
            "- name: transform_one\n"
            "  plugin: passthrough\n"
            "  input: primary\n"
            "  on_success: out\n"
            "  on_error: discard\n"
            "  on_succes: lost\n",
            "transforms[0].on_succes",
        ),
        (
            "transforms:\n"
            "- name: transform_one\n"
            "  plugin: passthrough\n"
            "  input: primary\n"
            "  on_success: out\n"
            "  on_error: discard\n"
            "  trigger: {count: 2}\n",
            "transforms[0].trigger",
        ),
        (
            "gates:\n- name: gate_one\n  input: primary\n  condition: 'True'\n  on_error: discard\n  routes: {true: out}\n  routs: {true: lost}\n",
            "gates[0].routs",
        ),
        (
            "aggregations:\n"
            "- name: aggregation_one\n"
            "  plugin: batch_stats\n"
            "  input: primary\n"
            "  on_success: out\n"
            "  on_error: discard\n"
            "  output_mod: row\n",
            "aggregations[0].output_mod",
        ),
        (
            "coalesce:\n- name: joined\n  branches: [left, right]\n  policy: require_all\n  merge: nested\n  optionz: {}\n",
            "coalesce[0].optionz",
        ),
        ("", "sinks.out.on_write_failur"),
    ],
)
def test_composition_state_from_runtime_yaml_rejects_unknown_structural_fields(
    section_yaml: str,
    expected_path: str,
) -> None:
    """Runtime model extra=forbid must survive the Composer import boundary."""
    doc = _minimal_pipeline_doc()
    if expected_path == "sources.primary.on_succes":
        doc = doc.replace("    on_success: out\n", "    on_success: out\n    on_succes: lost\n", 1)
    elif expected_path == "sinks.out.on_write_failur":
        doc = doc.replace("    on_write_failure: discard\n", "    on_write_failure: discard\n    on_write_failur: lost\n", 1)
    else:
        doc += section_yaml

    with pytest.raises(RuntimeYamlImportError) as exc_info:
        composition_state_from_runtime_yaml(doc)
    entry_path, field = expected_path.rsplit(".", 1)
    assert entry_path in str(exc_info.value)
    assert field in str(exc_info.value)


def test_source_from_runtime_entry_rejects_non_mapping_entry() -> None:
    with pytest.raises(RuntimeYamlImportError, match=r"sources\.s must be a mapping"):
        _source_from_runtime_entry("s", ["not", "a", "mapping"])


def test_source_from_runtime_entry_rejects_conflicting_validation_failure_spellings() -> None:
    """Compatibility aliases may agree, but one cannot silently override another."""
    with pytest.raises(RuntimeYamlImportError, match="conflicting on_validation_failure"):
        _source_from_runtime_entry(
            "s",
            {
                "plugin": "csv",
                "on_success": "out",
                "on_validation_failure": "discard",
                "options": {"on_validation_failure": "quarantine"},
            },
        )


def test_source_from_runtime_entry_rejects_new_unclassified_runtime_field(monkeypatch: pytest.MonkeyPatch) -> None:
    """A future runtime field stays closed until the importer handles it."""
    monkeypatch.setitem(SourceSettings.model_fields, "future_control", SourceSettings.model_fields["plugin"])

    with pytest.raises(RuntimeYamlImportError, match="future_control"):
        _source_from_runtime_entry(
            "s",
            {
                "plugin": "csv",
                "on_success": "out",
                "options": {},
                "future_control": "must-survive",
            },
        )


def test_composition_state_from_runtime_yaml_rejects_nested_non_string_option_key() -> None:
    """JSON persistence must not collapse YAML ``1`` and ``"1"`` keys."""
    doc = _minimal_pipeline_doc().replace(
        "      path: in.csv\n",
        '      path: in.csv\n      labels:\n        1: integer-key\n        "1": string-key\n',
        1,
    )

    with pytest.raises(RuntimeYamlImportError, match=r"sources\.primary\.options\.labels.*non-string mapping key 1"):
        composition_state_from_runtime_yaml(doc)


@pytest.mark.parametrize("authored", ["", None])
def test_source_from_runtime_entry_rejects_unspecified_validation_failure(
    authored: object,
) -> None:
    """Public imports never select discard for an unspecified choice."""
    with pytest.raises(RuntimeYamlImportError, match="on_validation_failure"):
        _source_from_runtime_entry(
            "s",
            {"plugin": "csv", "on_success": "rows", "options": {}, "on_validation_failure": authored},
        )


@pytest.mark.parametrize("carrier", ["entry", "options"])
@pytest.mark.parametrize("authored", [17, False, [], {"route": "quarantine"}])
def test_runtime_yaml_import_rejects_malformed_source_validation_failure(carrier: str, authored: object) -> None:
    entry: dict[str, object] = {"plugin": "csv", "on_success": "rows"}
    if carrier == "entry":
        entry["on_validation_failure"] = authored
    else:
        entry["options"] = {"on_validation_failure": authored}
    document = yaml.safe_dump({"sources": {"primary": entry}})
    with pytest.raises(RuntimeYamlImportError, match=r"sources\.item\.on_validation_failure requires an explicit non-empty string"):
        composition_state_from_runtime_yaml(document)


@pytest.mark.parametrize("carrier", ["entry", "options"])
@pytest.mark.parametrize("spelling", ["missing", "null", "empty"])
def test_runtime_yaml_import_rejects_unspecified_source_validation_failure(carrier: str, spelling: str) -> None:
    entry: dict[str, object] = {"plugin": "csv", "on_success": "rows"}
    if spelling != "missing":
        authored = None if spelling == "null" else ""
        if carrier == "entry":
            entry["on_validation_failure"] = authored
        else:
            entry["options"] = {"on_validation_failure": authored}
    with pytest.raises(RuntimeYamlImportError, match="on_validation_failure"):
        composition_state_from_runtime_yaml(yaml.safe_dump({"sources": {"primary": entry}}))


def test_nodes_from_runtime_list_rejects_non_sequence_section() -> None:
    with pytest.raises(RuntimeYamlImportError, match="transforms must be a list"):
        _nodes_from_runtime_list("not-a-list", "transforms", "transform")


@pytest.mark.parametrize(
    ("branches", "expected_input"),
    [
        (["a", "b"], "a"),
        ({"left": "a", "right": "b"}, "a"),
    ],
)
def test_nodes_from_runtime_list_derives_missing_coalesce_input_from_first_branch(
    branches: list[str] | dict[str, str],
    expected_input: str,
) -> None:
    nodes = _nodes_from_runtime_list(
        [{"name": "joined", "branches": branches, "policy": "require_all", "merge": "nested"}],
        "coalesce",
        "coalesce",
    )

    assert nodes[0].input == expected_input


def test_nodes_from_runtime_list_rejects_supplied_non_string_coalesce_input() -> None:
    with pytest.raises(RuntimeYamlImportError, match=r"coalesce\[0\]\.input must be a non-empty string"):
        _nodes_from_runtime_list(
            [{"name": "joined", "input": 7, "branches": ["a", "b"], "policy": "require_all", "merge": "nested"}],
            "coalesce",
            "coalesce",
        )


def test_nodes_from_runtime_list_rejects_coalesce_input_that_is_not_first_branch() -> None:
    with pytest.raises(RuntimeYamlImportError, match=r"coalesce\[0\]\.input must match its first branch input 'a'"):
        _nodes_from_runtime_list(
            [{"name": "joined", "input": "other", "branches": ["a", "b"], "policy": "require_all", "merge": "nested"}],
            "coalesce",
            "coalesce",
        )


@pytest.mark.parametrize("branches", [None, ["a"], {"left": "a"}])
def test_nodes_from_runtime_list_rejects_coalesce_without_two_branches(
    branches: list[str] | dict[str, str] | None,
) -> None:
    with pytest.raises(RuntimeYamlImportError, match=r"coalesce\[0\]\.branches must contain at least two input connections"):
        _nodes_from_runtime_list(
            [{"name": "joined", "branches": branches, "policy": "require_all", "merge": "nested"}],
            "coalesce",
            "coalesce",
        )


def test_outputs_from_runtime_sinks_rejects_non_mapping_sinks() -> None:
    with pytest.raises(RuntimeYamlImportError, match="sinks must be a mapping"):
        _outputs_from_runtime_sinks(["not", "a", "mapping"])


def test_composition_state_from_runtime_yaml_rejects_non_mapping_root() -> None:
    with pytest.raises(RuntimeYamlImportError, match="pipeline YAML must be a mapping"):
        composition_state_from_runtime_yaml("- not\n- a\n- mapping\n")


def test_composition_state_from_runtime_yaml_rejects_oversized_document() -> None:
    """Hardening: a paste over the character cap is rejected before parsing."""
    oversized = "sources:\n  source:\n    plugin: csv\n" + ("#" * (MAX_RUNTIME_YAML_IMPORT_CHARS + 1))
    assert MAX_RUNTIME_YAML_IMPORT_CHARS == 524_288
    with pytest.raises(RuntimeYamlImportError, match="exceeds the 524288 character import limit"):
        composition_state_from_runtime_yaml(oversized)
    # The limit itself is admitted: only the excess refuses.
    at_limit = "sources:\n  source:\n    plugin: csv\n"
    at_limit += "#" * (MAX_RUNTIME_YAML_IMPORT_CHARS - len(at_limit))
    try:
        composition_state_from_runtime_yaml(at_limit)
    except RuntimeYamlImportError as exc:
        assert "character import limit" not in str(exc)


def test_composition_state_from_runtime_yaml_rejects_malformed_yaml_syntax() -> None:
    """Hardening: genuinely non-YAML input is a categorized error, not a raw parser echo."""
    not_yaml = "sources: [unterminated\n  plugin: csv"
    with pytest.raises(RuntimeYamlImportError, match=r"^YAML parse failed: \w+Error$") as exc_info:
        composition_state_from_runtime_yaml(not_yaml)
    # Egress discipline: the error must name the exception class only, never
    # echo the pasted content back to the caller.
    assert "unterminated" not in str(exc_info.value)
    assert "plugin" not in str(exc_info.value)


def test_composition_state_from_runtime_yaml_rejects_non_pipeline_mapping() -> None:
    """Hardening: a valid YAML mapping that describes no pipeline section at all
    must not silently import as an empty (destructive-replace) composition.
    The closed key vocabulary provides the more actionable named diagnosis."""
    not_a_pipeline = "shopping_list:\n  - milk\n  - eggs\nnotes: just some random yaml\n"
    with pytest.raises(RuntimeYamlImportError, match=r"unknown keys \['notes', 'shopping_list'\]"):
        composition_state_from_runtime_yaml(not_a_pipeline)


def test_composition_state_from_runtime_yaml_rejects_empty_mapping() -> None:
    with pytest.raises(RuntimeYamlImportError, match="must define at least one pipeline section"):
        composition_state_from_runtime_yaml("{}\n")


@pytest.mark.parametrize(
    ("branches_yaml", "expected_branches", "expected_input"),
    [
        ("[control, treatment]", {"control": "control", "treatment": "treatment"}, "control"),
        (
            "\n      control_branch: control_scored\n      treatment_branch: treatment_scored",
            {"control_branch": "control_scored", "treatment_branch": "treatment_scored"},
            "control_scored",
        ),
    ],
)
def test_composition_state_from_runtime_yaml_imports_row_union_branches(
    branches_yaml: str,
    expected_branches: dict[str, str],
    expected_input: str,
) -> None:
    state = composition_state_from_runtime_yaml(
        f"""
row_unions:
  - name: variants
    branches: {branches_yaml}
    on_success: compared
"""
    )

    assert len(state.nodes) == 1
    row_union = state.nodes[0]
    assert row_union.node_type == "row_union"
    assert row_union.id == "variants"
    assert isinstance(row_union.branches, Mapping)
    assert row_union.branches == expected_branches
    assert row_union.input == expected_input
    assert row_union.on_success == "compared"
    assert row_union.timeout_seconds is None


def test_composition_state_from_runtime_yaml_imports_row_union_timeout_and_matching_input() -> None:
    state = composition_state_from_runtime_yaml(
        """
row_unions:
  - name: variants
    branches:
      control_branch: control_scored
      treatment_branch: treatment_scored
    input: control_scored
    on_success: compared
    timeout_seconds: 2.5
"""
    )

    row_union = state.nodes[0]
    assert row_union.input == "control_scored"
    assert row_union.timeout_seconds == 2.5


def test_composition_state_from_runtime_yaml_rejects_non_list_row_unions_section() -> None:
    with pytest.raises(RuntimeYamlImportError, match="row_unions must be a list"):
        composition_state_from_runtime_yaml(
            """
row_unions:
  variants:
    branches: [control, treatment]
    on_success: compared
"""
        )


@pytest.mark.parametrize(
    "branches_yaml",
    [
        "[control]",
        "[control, control]",
        "{control_branch: control_scored}",
    ],
)
def test_composition_state_from_runtime_yaml_rejects_row_union_without_two_unique_branches(branches_yaml: str) -> None:
    with pytest.raises(RuntimeYamlImportError, match=r"row_unions\[0\]\.branches must contain at least two unique branches"):
        composition_state_from_runtime_yaml(
            f"""
row_unions:
  - name: variants
    branches: {branches_yaml}
    on_success: compared
"""
        )


@pytest.mark.parametrize("on_success_line", ["", "    on_success: '   '"])
def test_composition_state_from_runtime_yaml_rejects_missing_or_blank_row_union_on_success(on_success_line: str) -> None:
    with pytest.raises(RuntimeYamlImportError, match=r"row_unions\[0\]\.on_success must be a non-empty string"):
        composition_state_from_runtime_yaml(
            f"""
row_unions:
  - name: variants
    branches: [control, treatment]
{on_success_line}
"""
        )


def test_composition_state_from_runtime_yaml_rejects_row_union_input_mismatch() -> None:
    with pytest.raises(RuntimeYamlImportError, match=r"row_unions\[0\]\.input must match its first branch input 'control'"):
        composition_state_from_runtime_yaml(
            """
row_unions:
  - name: variants
    branches: [control, treatment]
    input: other
    on_success: compared
"""
        )


@pytest.mark.parametrize("timeout_yaml", ["true", ".nan", ".inf", "-.inf", "0", "-1", "slow"])
def test_composition_state_from_runtime_yaml_rejects_invalid_row_union_timeout(timeout_yaml: str) -> None:
    with pytest.raises(
        RuntimeYamlImportError,
        match=r"row_unions\[0\]\.timeout_seconds must be a finite positive number",
    ):
        composition_state_from_runtime_yaml(
            f"""
row_unions:
  - name: variants
    branches: [control, treatment]
    on_success: compared
    timeout_seconds: {timeout_yaml}
"""
        )


def test_composition_state_from_runtime_yaml_maps_oversized_row_union_timeout_to_import_error() -> None:
    oversized_integer = "9" * 400

    with pytest.raises(
        RuntimeYamlImportError,
        match=r"row_unions\[0\]\.timeout_seconds must be a finite positive number",
    ):
        composition_state_from_runtime_yaml(
            f"""
row_unions:
  - name: variants
    branches: [control, treatment]
    on_success: compared
    timeout_seconds: {oversized_integer}
"""
        )


@pytest.mark.parametrize("field", ["plugin", "options", "policy", "merge", "condition", "unexpected"])
def test_composition_state_from_runtime_yaml_rejects_extra_or_inapplicable_row_union_fields(field: str) -> None:
    with pytest.raises(RuntimeYamlImportError, match=rf"row_unions\[0\] contains unknown or inapplicable field\(s\): \['{field}'\]"):
        composition_state_from_runtime_yaml(
            f"""
row_unions:
  - name: variants
    branches: [control, treatment]
    on_success: compared
    {field}: invalid
"""
        )


def test_composition_state_from_runtime_yaml_rejects_aliases() -> None:
    """Hardening: anchors/aliases are rejected outright (billion-laughs defense).

    A small document can otherwise compose into a vastly larger logical
    structure via alias object-sharing once something downstream (dict()
    copies, state.to_dict(), JSON persistence) walks every reference.
    """
    aliased = """
sources:
  source: &src
    plugin: csv
    on_success: out
    options:
      path: /data/blobs/input.csv
      on_validation_failure: discard
sinks:
  out:
    plugin: csv
    on_write_failure: discard
also: *src
"""
    with pytest.raises(RuntimeYamlImportError, match=r"^YAML parse failed: \w+Error$"):
        composition_state_from_runtime_yaml(aliased)


def test_composition_state_from_runtime_yaml_rejects_deeply_nested_document() -> None:
    """Hardening: deep-but-textually-small nesting must not crash with RecursionError.

    ~500 levels of ``a:\\n  a:\\n    a:\\n ...`` fits comfortably under
    MAX_RUNTIME_YAML_IMPORT_CHARS but exhausts CPython's default recursion
    limit inside PyYAML's pure-Python composer/constructor if uncaught.
    """
    depth = 500
    lines = ["  " * i + "a:" for i in range(depth)]
    lines.append("  " * depth + "1")
    deeply_nested = "\n".join(lines)
    assert len(deeply_nested) < MAX_RUNTIME_YAML_IMPORT_CHARS
    with pytest.raises(RuntimeYamlImportError, match=r"^YAML parse failed: \w+Error$"):
        composition_state_from_runtime_yaml(deeply_nested)


def test_composition_state_from_runtime_yaml_rejects_inline_blob_ref() -> None:
    with pytest.raises(RuntimeYamlImportError, match="blob_ref must be supplied via source_blob_ids"):
        composition_state_from_runtime_yaml(
            """
sources:
  source:
    plugin: csv
    on_success: out
    options:
      path: /data/blobs/input.csv
      blob_ref: 98b1357d-5aab-4fb3-85b4-5ad643912e84
sinks:
  out:
    plugin: csv
"""
        )


def test_composition_state_from_runtime_yaml_allows_terminal_aggregation() -> None:
    state = composition_state_from_runtime_yaml(
        """
sources:
  source:
    plugin: csv
    on_success: batch_in
    options:
      path: /data/blobs/input.csv
      on_validation_failure: discard
aggregations:
  - name: batch
    plugin: batch_top_k
    input: batch_in
    on_error: discard
    options:
      field: category
sinks:
  out:
    plugin: csv
    on_write_failure: discard
"""
    )

    assert state.nodes[0].node_type == "aggregation"
    assert state.nodes[0].on_success is None


def test_composition_state_from_runtime_yaml_preserves_named_gate_error_route() -> None:
    state = composition_state_from_runtime_yaml(
        """
sources:
  source:
    plugin: csv
    on_success: gate_in
    options:
      path: /data/blobs/input.csv
      on_validation_failure: discard
gates:
  - name: threshold
    input: gate_in
    condition: row['amount'] > 500
    routes:
      true: high
      false: standard
    on_error: gate_errors
sinks:
  high:
    plugin: csv
    on_write_failure: discard
  standard:
    plugin: csv
    on_write_failure: discard
  gate_errors:
    plugin: csv
    on_write_failure: discard
"""
    )

    assert state.nodes[0].node_type == "gate"
    assert state.nodes[0].on_error == "gate_errors"


def test_composition_state_from_runtime_yaml_rejects_missing_gate_error_route() -> None:
    with pytest.raises(RuntimeYamlImportError, match="on_error") as caught:
        composition_state_from_runtime_yaml(
            """
sources:
  source:
    plugin: csv
    on_success: gate_in
    options:
      path: /data/blobs/input.csv
      on_validation_failure: discard
gates:
  - name: threshold
    input: gate_in
    condition: row['amount'] > 500
    routes:
      true: high
      false: standard
sinks:
  high:
    plugin: csv
    on_write_failure: discard
  standard:
    plugin: csv
    on_write_failure: discard
"""
        )

    assert "sink name" in str(caught.value) and "'discard'" in str(caught.value)


def test_composition_state_from_runtime_yaml_rejects_missing_transform_error_route() -> None:
    with pytest.raises(RuntimeYamlImportError, match=r"transforms\.item\.on_error"):
        composition_state_from_runtime_yaml(
            """
sources:
  source:
    plugin: csv
    on_success: transform_in
    options:
      path: /data/blobs/input.csv
      on_validation_failure: discard
transforms:
  - name: normalize
    plugin: field_mapper
    input: transform_in
    on_success: out
    options:
      mapping:
        body: text
sinks:
  out:
    plugin: csv
    on_write_failure: discard
"""
        )


def test_composition_state_from_runtime_yaml_rejects_missing_aggregation_error_route() -> None:
    with pytest.raises(RuntimeYamlImportError, match=r"aggregations\.item\.on_error"):
        composition_state_from_runtime_yaml(
            """
sources:
  source:
    plugin: csv
    on_success: batch_in
    options:
      path: /data/blobs/input.csv
      on_validation_failure: discard
aggregations:
  - name: batch
    plugin: batch_top_k
    input: batch_in
    on_success: out
    options:
      field: category
sinks:
  out:
    plugin: csv
    on_write_failure: discard
"""
        )


def test_composition_state_from_runtime_yaml_rejects_missing_sink_write_failure_route() -> None:
    with pytest.raises(RuntimeYamlImportError, match=r"sinks\.item\.on_write_failure"):
        composition_state_from_runtime_yaml(
            """
sources:
  source:
    plugin: csv
    on_success: out
    options:
      path: /data/blobs/input.csv
      on_validation_failure: discard
sinks:
  out:
    plugin: csv
"""
        )


def test_composition_state_from_runtime_yaml_rejects_unpreservable_coalesce_fields() -> None:
    with pytest.raises(RuntimeYamlImportError, match="unsupported coalesce field"):
        composition_state_from_runtime_yaml(
            """
sources:
  source:
    plugin: csv
    on_success: a
    options:
      path: /data/blobs/input.csv
      on_validation_failure: discard
coalesce:
  - name: joined
    branches:
      - a
      - b
    policy: quorum
    merge: nested
    quorum_count: 2
sinks:
  out:
    plugin: csv
"""
        )


def test_composer_cannot_author_union_collision_policy_fail() -> None:
    """Composer/runtime agreement for the union-collision refusal: the runtime
    refuses a union coalesce under ``union_collision_policy: fail`` whose every
    merge is certain to collide (``certain_union_collisions``). The composer
    has no mirror of that predicate because it cannot express the shape at
    all — NodeSpec carries no collision policy (every composer coalesce runs
    the default ``last_wins``) and importing one is refused. If the composer
    ever gains the field, this pin fails and the predicate must be mirrored."""
    from dataclasses import fields

    assert "union_collision_policy" not in {field.name for field in fields(NodeSpec)}
    with pytest.raises(RuntimeYamlImportError, match=r"unsupported coalesce field.*union_collision_policy"):
        composition_state_from_runtime_yaml(
            """
coalesce:
  - name: joined
    branches: [a, b]
    policy: require_all
    merge: union
    union_collision_policy: fail
"""
        )


def test_composition_state_from_runtime_yaml_preserves_coalesce_timeout() -> None:
    state = composition_state_from_runtime_yaml(
        """
coalesce:
  - name: joined
    branches: [a, b]
    policy: require_all
    merge: nested
    timeout_seconds: 4.25
"""
    )

    assert state.nodes[0].node_type == "coalesce"
    assert state.nodes[0].timeout_seconds == 4.25


def test_composition_state_from_runtime_yaml_maps_oversized_coalesce_timeout_to_import_error() -> None:
    oversized_integer = "9" * 400

    with pytest.raises(
        RuntimeYamlImportError,
        match=r"coalesce\[0\]\.timeout_seconds must be a finite positive number",
    ):
        composition_state_from_runtime_yaml(
            f"""
coalesce:
  - name: joined
    branches: [a, b]
    policy: require_all
    merge: nested
    timeout_seconds: {oversized_integer}
"""
        )


def test_composition_state_from_runtime_yaml_round_trips_runtime_sections() -> None:
    pipeline_yaml = """
sources:
  source:
    plugin: csv
    on_success: gate_in
    options:
      path: /data/blobs/input.csv
      schema:
        mode: observed
      on_validation_failure: discard
transforms:
  - name: normalize
    plugin: field_mapper
    input: gate_in
    on_success: main
    on_error: discard
    options:
      mapping:
        body: text
      schema:
        mode: observed
gates:
  - name: split
    input: main
    condition: text != ''
    on_error: discard
    routes:
      true: accepted
      false: rejected
aggregations:
  - name: batch
    plugin: batch_top_k
    input: accepted
    on_success: batch_out
    on_error: discard
    trigger:
      count: 10
    options:
      field: category
coalesce:
  - name: joined
    branches:
      - batch_out
      - rejected
    policy: best_effort
    merge: nested
    on_success: audit
sinks:
  audit:
    plugin: json
    options:
      path: outputs/audit.json
    on_write_failure: discard
  rejected:
    plugin: csv
    options:
      path: outputs/rejected.csv
    on_write_failure: discard
"""

    state = composition_state_from_runtime_yaml(pipeline_yaml)
    exported = yaml.safe_load(generate_yaml(state))

    assert exported["sources"]["source"]["plugin"] == "csv"
    assert exported["transforms"][0]["name"] == "normalize"
    assert exported["gates"][0]["routes"] == {"true": "accepted", "false": "rejected"}
    assert exported["aggregations"][0]["trigger"] == {"count": 10}
    assert exported["coalesce"][0]["on_success"] == "audit"
    assert set(exported["sinks"]) == {"audit", "rejected"}


def test_composition_state_from_runtime_yaml_reimports_generate_public_yaml_output() -> None:
    """Hardening regression guard: T-1's whole point is the export -> import
    round trip, so the hardening added in this pass (no-alias pre-scan,
    recursion-safety, non-pipeline-mapping gate) must not break re-importing
    what the composer's own public export (``generate_public_yaml``, the
    function ``GET /state/yaml`` actually calls) produces.

    Also empirically confirms ``generate_public_yaml`` never emits YAML
    anchors/aliases for a representative multi-node/multi-sink state --
    if it ever did (e.g. from a future change that shares an options dict
    object across nodes), the no-alias pre-scan added in this pass would
    reject the composer's own export, and this test would catch it.
    """
    state = CompositionState(
        version=1,
        sources={
            "source": SourceSpec(
                plugin="csv",
                on_success="gate_in",
                options={"path": "/data/blobs/input.csv"},
                on_validation_failure="discard",
            ),
        },
        nodes=(
            NodeSpec(
                id="normalize",
                node_type="transform",
                plugin="field_mapper",
                input="gate_in",
                on_success="main",
                on_error="discard",
                options={"mapping": {"body": "text"}},
                condition=None,
                routes=None,
                fork_to=None,
                branches=None,
                policy=None,
                merge=None,
            ),
            NodeSpec(
                id="split",
                node_type="gate",
                plugin=None,
                input="main",
                on_success=None,
                on_error="discard",
                options={},
                condition="text != ''",
                routes={"true": "accepted", "false": "rejected"},
                fork_to=None,
                branches=None,
                policy=None,
                merge=None,
            ),
            NodeSpec(
                id="batch",
                node_type="aggregation",
                plugin="batch_top_k",
                input="accepted",
                on_success="batch_out",
                on_error="discard",
                options={"field": "category"},
                condition=None,
                routes=None,
                fork_to=None,
                branches=None,
                policy=None,
                merge=None,
            ),
        ),
        edges=(),
        outputs=(
            OutputSpec(name="audit", plugin="json", options={"path": "outputs/audit.json"}, on_write_failure="discard"),
            OutputSpec(name="rejected", plugin="csv", options={"path": "outputs/rejected.csv"}, on_write_failure="discard"),
        ),
        metadata=PipelineMetadata(name="Round trip test", description=""),
    )

    exported_yaml = generate_public_yaml(state)

    # No anchor/alias markers -- confirms the no-alias pre-scan's rejection
    # of aliases (added for the billion-laughs defense) has no cost against
    # the composer's own export shape.
    assert "&" not in exported_yaml.split("\n")[0:1][0]  # sanity: not YAML-document-start noise
    assert not any(line.strip().split(":")[-1].strip().startswith(("&", "*")) for line in exported_yaml.splitlines() if ":" in line)

    reimported = composition_state_from_runtime_yaml(exported_yaml)
    assert set(reimported.sources) == {"source"}
    assert [n.id for n in reimported.nodes] == ["normalize", "split", "batch"]
    assert {o.name for o in reimported.outputs} == {"audit", "rejected"}


def test_composition_state_from_runtime_yaml_stages_llm_review_requirements() -> None:
    """Imported LLM nodes carry the same default pending review requirements
    every composer mutation path stages (elspeth-ae5160c3cb). Without them the
    run gate blocks fail-closed (requirement-None enumerator branch) while the
    interpretation-event writer boundary refuses to surface a resolvable card,
    leaving the imported pipeline permanently blocked."""
    state = composition_state_from_runtime_yaml(
        """
sources:
  source:
    plugin: csv
    on_success: score
    on_validation_failure: discard
    options:
      schema:
        mode: observed
transforms:
- name: score
  plugin: llm
  input: source
  on_success: main
  on_error: discard
  options:
    model: anthropic/claude-haiku-4.5
    prompt_template: 'Score this: {{ row.value }}'
sinks:
  main:
    plugin: csv
    options:
      path: outputs/out.csv
    on_write_failure: discard
"""
    )
    node = next(n for n in state.nodes if n.plugin == "llm")
    requirements = {r["kind"]: r for r in node.options["interpretation_requirements"]}
    assert set(requirements) == {"llm_prompt_template", "llm_model_choice"}
    pt = requirements["llm_prompt_template"]
    assert pt["status"] == "pending"
    assert pt["draft"] == "Score this: {{ row.value }}"
    assert pt["user_term"] == "llm_prompt_template:score"
    mc = requirements["llm_model_choice"]
    assert mc["status"] == "pending"
    assert mc["draft"] == "anthropic/claude-haiku-4.5"
    assert mc["user_term"] == "llm_model_choice:score"


def test_composition_state_from_runtime_yaml_does_not_stage_reviews_on_non_llm_nodes() -> None:
    """The auto-stagers are LLM-scoped no-ops: a non-llm transform imports
    with its options untouched."""
    state = composition_state_from_runtime_yaml(
        """
transforms:
- name: normalize
  plugin: field_normalizer
  input: source
  on_success: main
  on_error: discard
  options:
    field: category
"""
    )
    node = next(n for n in state.nodes if n.id == "normalize")
    assert node.options == {"field": "category"}


# --- Structural queue fan-in import (elspeth-a5b86149d4 / elspeth-6421ffa028) ---


def _sole_queue(state: CompositionState) -> NodeSpec:
    queues = [node for node in state.nodes if node.node_type == "queue"]
    assert len(queues) == 1, [node.node_type for node in state.nodes]
    return queues[0]


def test_queues_from_runtime_mapping_rejects_non_mapping_section() -> None:
    """Trust-boundary test_ref: a non-mapping ``queues`` value is rejected."""
    with pytest.raises(RuntimeYamlImportError, match="queues must be a mapping"):
        _queues_from_runtime_mapping(["not", "a", "mapping"])


def test_queues_from_runtime_mapping_returns_empty_for_missing_section() -> None:
    assert _queues_from_runtime_mapping(None) == []


def test_composition_state_from_runtime_yaml_recognizes_queues_only_section() -> None:
    """``queues`` is a first-class pipeline section: a document defining only a
    queue is a pipeline export, not an empty (destructive-replace) import."""
    state = composition_state_from_runtime_yaml("queues:\n  inbound: {}\n")
    queue = _sole_queue(state)
    assert queue.id == "inbound"
    assert queue.input == "inbound"


def test_composition_state_from_runtime_yaml_imports_empty_queue() -> None:
    state = composition_state_from_runtime_yaml(
        """
sources:
  orders:
    plugin: csv
    on_success: inbound
    on_validation_failure: discard
    options:
      schema:
        mode: observed
queues:
  inbound: {}
transforms:
- name: normalize
  plugin: passthrough
  input: inbound
  on_success: main
  on_error: discard
  options:
    schema:
      mode: observed
sinks:
  main:
    plugin: csv
    options:
      path: outputs/out.csv
    on_write_failure: discard
"""
    )
    queue = _sole_queue(state)
    assert queue.id == "inbound"
    assert queue.node_type == "queue"
    assert queue.plugin is None
    assert queue.input == "inbound"
    assert queue.on_success is None
    assert queue.options == {}
    assert queue_node_contract_error(queue) is None


def test_composition_state_from_runtime_yaml_imports_queue_with_description() -> None:
    state = composition_state_from_runtime_yaml(
        """
queues:
  inbound:
    description: Orders and refunds interleave here
"""
    )
    queue = _sole_queue(state)
    assert queue.options == {"description": "Orders and refunds interleave here"}
    assert queue_node_contract_error(queue) is None


def test_composition_state_from_runtime_yaml_rejects_non_mapping_queues_value() -> None:
    with pytest.raises(RuntimeYamlImportError, match="queues must be a mapping"):
        composition_state_from_runtime_yaml("queues:\n  - inbound\n")


def test_composition_state_from_runtime_yaml_rejects_non_mapping_queue_entry() -> None:
    with pytest.raises(RuntimeYamlImportError, match=r"queues\.inbound must be a mapping"):
        composition_state_from_runtime_yaml("queues:\n  inbound:\n    - not\n    - a\n    - mapping\n")


def test_composition_state_from_runtime_yaml_rejects_empty_queue_name() -> None:
    with pytest.raises(RuntimeYamlImportError, match="queues keys must be non-empty strings"):
        composition_state_from_runtime_yaml("queues:\n  '': {}\n")


def test_composition_state_from_runtime_yaml_rejects_unknown_queue_field() -> None:
    with pytest.raises(RuntimeYamlImportError, match=r"queues\.inbound contains unknown field\(s\): \['priority'\]"):
        composition_state_from_runtime_yaml("queues:\n  inbound:\n    priority: 5\n")


def test_composition_state_from_runtime_yaml_rejects_mixed_type_unknown_queue_fields() -> None:
    with pytest.raises(RuntimeYamlImportError, match=r"queues\.inbound contains unknown field\(s\): \[1, 'priority'\]"):
        composition_state_from_runtime_yaml("queues:\n  inbound:\n    priority: 5\n    1: invalid\n")


def test_composition_state_from_runtime_yaml_rejects_non_string_queue_description() -> None:
    with pytest.raises(RuntimeYamlImportError, match=r"queues\.inbound\.description must be a string"):
        composition_state_from_runtime_yaml("queues:\n  inbound:\n    description: 7\n")


def test_composition_state_from_runtime_yaml_imports_multi_source_queue_example() -> None:
    """The shipped fan-in example imports with its queue preserved and validates."""
    example = _REPO_ROOT / "examples" / "multi_source_queue" / "settings.yaml"
    state = composition_state_from_runtime_yaml(example.read_text(encoding="utf-8"))

    queue = _sole_queue(state)
    assert queue.id == "inbound"
    assert set(state.sources) == {"orders", "refunds"}
    assert [source.on_success for source in state.sources.values()] == ["inbound", "inbound"]

    result = state.validate()
    assert result.is_valid, [entry.message for entry in result.errors]


def test_composition_state_from_runtime_yaml_queue_options_unchanged_by_review_stamp() -> None:
    """Drift guard: the imported-node review-stamp map is a pure no-op for a
    queue (plugin=None), so its options survive byte-for-byte and it stays a
    canonical queue (elspeth-ae5160c3cb interplay with elspeth-a5b86149d4)."""
    bare = _sole_queue(composition_state_from_runtime_yaml("queues:\n  inbound: {}\n"))
    assert dict(bare.options) == {}
    assert queue_node_contract_error(bare) is None

    described = _sole_queue(composition_state_from_runtime_yaml("queues:\n  inbound:\n    description: interleave point\n"))
    assert dict(described.options) == {"description": "interleave point"}
    assert queue_node_contract_error(described) is None


# ---------------------------------------------------------------------------
# Every modelled section has an EXPLICIT outcome (elspeth-9482eda744)
# ---------------------------------------------------------------------------

# THE AUTHORITY. Deriving the parametrisation from the settings model — rather
# than restating a section list here — is what makes a newly added
# ElspethSettings section arrive as a NEW failing test case instead of being
# silently dropped by an importer nobody remembered to update.
_ELSPETH_SETTINGS_SECTIONS = frozenset(ElspethSettings.model_fields)

# One minimal, VALID document fragment per section. Hand-written on purpose:
# these are the probe inputs, not a restatement of the importer's own list, and
# each must be independently valid for its section's schema.
_SECTION_PROBE_YAML: dict[str, str] = {
    "aggregations": "aggregations:\n- name: agg\n  plugin: batch_stats\n  input: out\n  on_success: out\n  on_error: discard\n  options:\n    schema:\n      mode: observed\n",
    "checkpoint": "checkpoint:\n  enabled: true\n",
    "coalesce": (
        "coalesce:\n- name: co\n  branches: {left: left, right: right}\n  policy: require_all\n  merge: union\n  on_success: out\n"
    ),
    "collection_probes": "collection_probes:\n- collection: c\n  plugin: chroma\n  options: {}\n",
    "collectors": "collectors:\n- name: col\n  plugin: passthrough\n  input: out\n  on_success: out\n  options: {}\n",
    "commencement_gates": 'commencement_gates:\n- name: ready\n  condition: "1 > 0"\n',
    "concurrency": "concurrency:\n  max_workers: 2\n",
    "default_llm_profile": "default_llm_profile: fast\n",
    "depends_on": "depends_on:\n- name: dep\n  path: other.yaml\n",
    "gates": "gates:\n- name: g\n  input: out\n  condition: \"True\"\n  on_error: discard\n  routes:\n    'true': out\n",
    "landscape": "landscape:\n  url: sqlite:///runs/audit.db\n",
    "llm_profiles": "llm_profiles:\n  fast:\n    provider: openrouter\n    model: test\n",
    "max_bound_region_depth": "max_bound_region_depth: 3\n",
    "max_expand_group_width": "max_expand_group_width: 500\n",
    "payload_store": "payload_store:\n  retention_days: 30\n",
    "queues": "queues:\n  inbound: {}\n",
    "rate_limit": "rate_limit:\n  default_limiter_wait_seconds: 2.5\n  services:\n    api:\n      limiter_wait_seconds: 1.5\n",
    "replay_from": "replay_from: run-123\n",
    "retry": "retry:\n  max_attempts: 2\n",
    "row_unions": "row_unions:\n- name: ru\n  branches: [left, right]\n  on_success: out\n",
    "run_mode": "run_mode: normal\n",
    "scopes": (
        "collectors:\n"
        "- name: col\n"
        "  plugin: batch_stats\n"
        "  input: out\n"
        "  on_success: out\n"
        "  options: {}\n"
        "scopes:\n"
        "- name: sc\n"
        "  opener: out\n"
        "  closer: col\n"
        "  policy: all\n"
    ),
    "sinks": "",  # already present in the base document
    "sources": "",  # already present in the base document
    "telemetry": "telemetry:\n  enabled: false\n",
    "transforms": "transforms:\n- name: t\n  plugin: passthrough\n  input: out\n  on_success: out\n  on_error: discard\n  options:\n    schema:\n      mode: observed\n",
}


def _section_survived(state: CompositionState, section: str) -> bool:
    """Did the section leave an observable trace in the imported state?

    Deliberately structural rather than a whitelist of section names: the
    question this test asks is "is it REPRESENTED", and the composition state
    represents a section as sources, nodes, or outputs.
    """
    if section in {"sources", "source"}:
        return bool(state.sources)
    if section == "sinks":
        return bool(state.outputs)
    if section == "scopes":
        return any(node.scope_name is not None for node in state.nodes)
    return bool(state.nodes) and any(_node_matches_section(node, section) for node in state.nodes)


def _node_matches_section(node: NodeSpec, section: str) -> str | bool:
    """A node kind bearing this section's name (transforms -> transform, ...)."""
    return node.node_type == section.rstrip("s") or node.node_type == section


def _minimal_pipeline_doc() -> str:
    """A valid one-source, one-sink pipeline the importer accepts."""
    return (
        "sources:\n"
        "  primary:\n"
        "    plugin: csv\n"
        "    on_success: out\n"
        "    on_validation_failure: discard\n"
        "    options:\n"
        "      path: in.csv\n"
        "      schema:\n"
        "        mode: observed\n"
        "sinks:\n"
        "  out:\n"
        "    plugin: json\n"
        "    on_write_failure: discard\n"
        "    options:\n"
        "      path: out.jsonl\n"
        "      schema:\n"
        "        mode: observed\n"
    )


@pytest.mark.parametrize("section", sorted(_ELSPETH_SETTINGS_SECTIONS))
def test_every_modelled_section_is_imported_or_refused_by_name(section: str) -> None:
    """PER SECTION: a document carrying it either survives import, or is refused NAMING it.

    The defect this pins (elspeth-9482eda744): ``_PIPELINE_SECTION_KEYS`` was a
    hand-written subset of ``ElspethSettings.model_fields``, and every section
    outside it was discarded with no error, no warning, and no partial-import
    signal. A shipped example (examples/chroma_rag_indexed/query_pipeline.yaml)
    lost its ``commencement_gates`` — an admission control gating the run on a
    non-empty corpus — and the import reported SUCCESS.

    Silence reading as fidelity is the defect, not the omission. An importer
    may legitimately decline a section; it may not pretend it was never there.

    WHY PARAMETRISED OVER THE AUTHORITY RATHER THAN A SET COMPARISON: a
    set-vs-set assertion between two hand-written frozensets passes when a
    mutation adds a member to BOTH — the hole that survives in
    ``yaml_generator``'s node-type drift check. Driving the parametrisation
    from ``ElspethSettings.model_fields`` means a NEW settings section arrives
    here as a NEW test case that must be classified, and the behavioural
    assertion below cannot be satisfied by a matching restatement.
    """
    from elspeth.web.composer.yaml_importer import _INTENTIONALLY_DROPPED_SECTIONS

    doc = _minimal_pipeline_doc() + _SECTION_PROBE_YAML[section]

    if section in _INTENTIONALLY_DROPPED_SECTIONS:
        # THIRD OUTCOME. A ratified decision to drop the section is not the
        # defect: ``landscape`` is omitted from the composer's own export on
        # purpose (yaml_generator.py:392, security fix S1), so an imported
        # audit URL must NOT reach composer state, and refusing the document
        # instead would make 81 of the 94 shipped examples unimportable.
        # What the defect actually is, is an UNDOCUMENTED drop — so the bar
        # here is that the exemption cites the decision that authorises it.
        composition_state_from_runtime_yaml(doc)
        assert _INTENTIONALLY_DROPPED_SECTIONS[section].strip(), (
            f"Section {section!r} is dropped deliberately, which is legitimate — but the exemption "
            f"must record WHY, so the next reader can tell a ratified decision from an oversight."
        )
        return

    if section in _PIPELINE_SECTION_KEYS:
        state = composition_state_from_runtime_yaml(doc)
        # Imported rather than refused: the section's content must be
        # REPRESENTED, not swallowed. A bare "no exception" is exactly the
        # silent-drop defect.
        assert _section_survived(state, section), (
            f"Section {section!r} imported without error but left no trace in the composition state. "
            f"That is the silent drop this test exists to forbid: refuse it by name, or carry it."
        )
        return

    with pytest.raises(RuntimeYamlImportError, match=section):
        composition_state_from_runtime_yaml(doc)


_FOLDER_OF_THE_FILE = "/srv/folder-named-by-the-file"


@pytest.mark.parametrize(
    "section",
    [
        f"payload_store:\n  base_path: {_FOLDER_OF_THE_FILE}\n",
        f"payload_store:\n  backend: filesystem\n  base_path: {_FOLDER_OF_THE_FILE}\n",
        "payload_store: {}\n",
    ],
)
def test_the_payload_folder_of_a_file_is_left_out_of_the_import(section: str) -> None:
    """The deployment supplies the folder, so the file's own reaches neither state, export nor run settings."""
    imported = composition_state_from_runtime_yaml(_minimal_pipeline_doc() + section)
    exported = generate_yaml(imported)
    run_settings = load_settings_from_yaml_string(resolve_runtime_yaml_paths(exported, "/srv/data"), expand_env_vars=False)

    assert imported == composition_state_from_runtime_yaml(_minimal_pipeline_doc())
    assert _FOLDER_OF_THE_FILE not in json.dumps(imported.to_dict())
    assert "payload_store" not in yaml.safe_load(exported)
    assert composition_state_from_runtime_yaml(exported).to_dict() == imported.to_dict()
    assert run_settings.payload_store == PayloadStoreSettings()


@pytest.mark.parametrize(
    ("section", "named"),
    [
        ("payload_store:\n  base_path: payloads\n  retention_days: 30\n", "payload_store keys ['retention_days']"),
        ("payload_store:\n  shared: true\n  retention_days: 30\n", "payload_store keys ['retention_days', 'shared']"),
        ("payload_store:\n  base_paht: payloads\n", "payload_store keys ['base_paht']"),
        ("payload_store:\n  7: payloads\n", "payload_store keys [7]"),
        ("payload_store:\n  backend: s3\n  base_path: payloads\n", "payload_store keys ['backend']"),
        ("payload_store:\n  backend:\n", "payload_store keys ['backend']"),
        ("payload_store:\n", "payload_store is not a mapping"),
        ("payload_store: payloads\n", "payload_store is not a mapping"),
        ("payload_store: [base_path]\n", "payload_store is not a mapping"),
    ],
)
def test_a_payload_store_wish_that_the_import_would_lose_is_refused_by_name(section: str, named: str) -> None:
    with pytest.raises(RuntimeYamlImportError, match=re.escape(named)):
        composition_state_from_runtime_yaml(_minimal_pipeline_doc() + section)


def test_a_newly_modelled_section_is_refused_rather_than_dropped(monkeypatch: pytest.MonkeyPatch) -> None:
    """THE SIXTEENTH SECTION: an unclassified settings field must not pass through.

    This is the test that makes the DERIVATION load-bearing rather than
    decorative. The parametrised sweep above passes equally well against a
    hand-written list of the fifteen known sections — the very restatement that
    produced this defect — because today those fifteen are the whole set. Only a
    section nobody has classified separates the two implementations.

    Verified by mutation: pointing ``_reject_unimportable_sections`` at
    ``_DECLINED_SECTION_REASONS`` instead of ``ElspethSettings.model_fields``
    leaves the sweep green and turns THIS test red — the new section passes
    straight through and is silently dropped, exactly as the original fifteen
    were.
    """
    from elspeth.core.config import ElspethSettings
    from elspeth.web.composer import yaml_importer

    monkeypatch.setitem(ElspethSettings.model_fields, "brand_new_section", ElspethSettings.model_fields["run_mode"])

    doc = _minimal_pipeline_doc() + "brand_new_section: 1\n"

    with pytest.raises(yaml_importer.RuntimeYamlImportError, match="brand_new_section"):
        composition_state_from_runtime_yaml(doc)


def _transform_options_doc(transform_options: dict[str, object]) -> str:
    """One source -> one reference_join transform -> one sink."""
    return yaml.safe_dump(
        {
            "sources": {
                "primary": {
                    "plugin": "csv",
                    "on_success": "lookup_in",
                    "on_validation_failure": "discard",
                    "options": {"path": "in.csv", "schema": {"mode": "observed"}},
                }
            },
            "transforms": [
                {
                    "name": "lookup",
                    "plugin": "reference_join",
                    "input": "lookup_in",
                    "on_success": "out",
                    "on_error": "discard",
                    "options": transform_options,
                }
            ],
            "sinks": {"out": {"plugin": "json", "on_write_failure": "discard", "options": {"path": "out.jsonl"}}},
        },
        sort_keys=False,
    )


# What the pre-fix public projection left behind when it scrubbed only the
# ``blob_ref`` key out of a transform's uploaded-file marker.
_HEADLESS_INLINE_FRAGMENT = {"mode": "inline_content", "sha256": "ab" * 32, "encoding": "utf-8"}


@pytest.mark.parametrize(
    ("transform_options", "fragment_path"),
    [
        (
            {"tables": {"t": {"reference_content": _HEADLESS_INLINE_FRAGMENT, "reference_format": "csv"}}},
            "transforms[0].options.tables.t.reference_content",
        ),
        ({"parts": ["intro", _HEADLESS_INLINE_FRAGMENT]}, "transforms[0].options.parts[1]"),
        ({"bound": {"mode": "bind_source"}}, "transforms[0].options.bound"),
    ],
)
def test_composition_state_from_runtime_yaml_refuses_headless_blob_marker_fragment(
    transform_options: dict[str, object], fragment_path: str
) -> None:
    with pytest.raises(RuntimeYamlImportError, match=re.escape(fragment_path)) as excinfo:
        composition_state_from_runtime_yaml(_transform_options_doc(transform_options))

    message = str(excinfo.value)
    assert "file" in message
    # Messages name the path, never the value (house rule for this module).
    assert "ab" * 32 not in message


def test_composition_state_from_runtime_yaml_keeps_ordinary_mode_options() -> None:
    """Negative control: a nested ``mode`` that is not a blob mode is plugin data."""
    options = {"tables": {"t": {"reference_content": "id\n1\n", "reference_format": "csv"}}, "schema": {"mode": "observed"}}

    state = composition_state_from_runtime_yaml(_transform_options_doc(options))

    assert state.nodes[0].options["schema"]["mode"] == "observed"


def test_composition_state_from_runtime_yaml_still_admits_a_whole_inline_marker() -> None:
    """Positive control: a complete marker is unchanged by the fragment rule."""
    marker = {"blob_ref": "22222222-2222-4222-8222-222222222222", **_HEADLESS_INLINE_FRAGMENT}
    options = {"tables": {"t": {"reference_content": marker, "reference_format": "csv"}}}

    state = composition_state_from_runtime_yaml(_transform_options_doc(options))

    assert state.nodes[0].options["tables"]["t"]["reference_content"]["blob_ref"] == marker["blob_ref"]


_CANONICAL_FORM_DRAFT = """
sources:
  rows_in:
    plugin: csv
    on_success: rows
    on_validation_failure: discard
    options: {path: input.csv, SOURCE_KEY: SOURCE}
aggregations:
  - name: NAME
    plugin: batch_stats
    input: rows
    on_success: totals
    on_error: discard
    options: {value_field: amount, extra: [1, {deep: NODE}]}
    trigger: {count: COUNT}
    expected_output_count: EXPECTED
sinks:
  totals:
    plugin: json
    on_write_failure: discard
    options: {path: out.jsonl, extra: SINK}
"""
_FITTING_VALUES = {
    "SOURCE_KEY": "note",
    "SOURCE": "1",
    "NAME": "stats",
    "NODE": "1",
    "COUNT": "5",
    "EXPECTED": "1",
    "SINK": "1",
}
_LONG = "100000000000000000000"
_HALF_PAIR = '"a\\ud800"'


def _canonical_form_draft(**values: str) -> str:
    text = _CANONICAL_FORM_DRAFT
    for name, value in (_FITTING_VALUES | values).items():
        text = text.replace(name, value)
    return text


@pytest.mark.parametrize(
    "values",
    [
        pytest.param({}, id="ordinary"),
        pytest.param({"NODE": "9007199254740991"}, id="largest-whole-number"),
        pytest.param({"NODE": "-9007199254740991"}, id="smallest-whole-number"),
        pytest.param({"NODE": "1.0e+30"}, id="large-decimal-number"),
        pytest.param({"NODE": f"'{_LONG}'"}, id="long-number-in-quotes"),
        pytest.param({"NODE": '"\\U0001F600"'}, id="character-outside-the-basic-plane"),
        pytest.param({"NODE": '"\\ud83d\\ude00"'}, id="character-in-two-escapes"),
        pytest.param({"SOURCE_KEY": '"\\ud83d\\ude00"'}, id="name-in-two-escapes"),
    ],
)
def test_the_import_keeps_values_that_have_a_canonical_form(values: dict[str, str]) -> None:
    state = composition_state_from_runtime_yaml(_canonical_form_draft(**values))
    canonical_json(json.loads(json.dumps(state.to_dict())))


def test_a_long_join_timeout_is_stored_as_a_decimal_number_and_kept() -> None:
    text = f"""
coalesce:
  - {{name: join, branches: [left, right], policy: best_effort, merge: union, on_success: totals, timeout_seconds: {_LONG}}}
sinks:
  totals: {{plugin: json, on_write_failure: discard, options: {{path: out.jsonl}}}}
"""
    canonical_json(composition_state_from_runtime_yaml(text).to_dict())


@pytest.mark.parametrize(
    ("values", "field"),
    [
        pytest.param({"SINK": "9007199254740992"}, "sinks.totals.options.extra", id="first-number-too-large"),
        pytest.param({"SINK": "-9007199254740992"}, "sinks.totals.options.extra", id="first-number-too-small"),
        pytest.param({"SOURCE": _LONG}, "sources.rows_in.options.note", id="source"),
        pytest.param({"NODE": _LONG}, "step stats.options.extra[1].deep", id="nested-step-option"),
        pytest.param({"COUNT": _LONG}, "step stats.trigger.count", id="trigger"),
        pytest.param({"EXPECTED": _LONG}, "step stats.expected_output_count", id="expected-output-count"),
    ],
)
def test_the_import_refuses_a_whole_number_without_a_canonical_form(values: dict[str, str], field: str) -> None:
    with pytest.raises(RuntimeYamlImportError) as refusal:
        composition_state_from_runtime_yaml(_canonical_form_draft(**values))
    assert str(refusal.value) == (
        f"{field} is a whole number beyond \u00b19007199254740991, which cannot be stored exactly. "
        "If the option takes text, put the number in quotes; otherwise use a smaller number"
    )


@pytest.mark.parametrize(
    ("values", "field"),
    [
        pytest.param({"NODE": _HALF_PAIR}, "step stats.options.extra[1].deep", id="value"),
        pytest.param({"SOURCE_KEY": _HALF_PAIR}, "sources.rows_in.options: the name a\\ud800", id="key"),
        pytest.param({"NODE": f"1, {_HALF_PAIR}: 2"}, "step stats.options.extra[1]: the name a\\ud800", id="nested-step-option-key"),
        pytest.param({"COUNT": f"5, condition: {_HALF_PAIR}"}, "step stats.trigger.condition", id="trigger"),
        pytest.param({"COUNT": f"5, {_HALF_PAIR}: 2"}, "step stats.trigger: the name a\\ud800", id="trigger-key"),
        pytest.param({"NAME": _HALF_PAIR}, "step a\\ud800.id", id="step-name"),
    ],
)
def test_the_import_refuses_text_without_a_canonical_form_and_its_message_can_be_sent(values: dict[str, str], field: str) -> None:
    with pytest.raises(RuntimeYamlImportError) as refusal:
        composition_state_from_runtime_yaml(_canonical_form_draft(**values))
    assert str(refusal.value) == f"{field} is not valid Unicode text (it contains half of a surrogate pair)"
    assert str(refusal.value).encode("utf-8")


@pytest.mark.parametrize(
    ("source_name", "key", "start", "end"),
    [
        ("n" * 100_000, 1, "sources.nnn", ".options contains non-string mapping key 1"),
        ("rows", b"k" * 100_000, "sources.rows.options contains non-string mapping key b'kkk", "kkk'"),
    ],
)
def test_a_refusal_keeps_its_start_and_end_and_a_bounded_length(source_name: str, key: object, start: str, end: str) -> None:
    source = {"plugin": "csv", "on_success": "out", "on_validation_failure": "discard", "options": {key: "x"}}
    document = {"sources": {source_name: source}, "sinks": {"out": {"plugin": "csv", "on_write_failure": "discard"}}}

    with pytest.raises(RuntimeYamlImportError) as refusal:
        composition_state_from_runtime_yaml(yaml.safe_dump(document))

    message = str(refusal.value)
    assert message.startswith(start)
    assert message.endswith(end)
    assert len(message) <= 2_000
