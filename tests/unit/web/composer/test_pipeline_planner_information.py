"""Planner information contracts exercised without provider fixtures."""

from collections.abc import Mapping

import pytest

from elspeth.contracts.composer_planner_audit import ComposerPlannerInformationClass as InformationClass
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.core.canonical import canonical_json
from elspeth.web.composer import pipeline_planner as planner
from elspeth.web.composer.received_arguments import ReceivedToolArguments


def _manifest_admits(key: str) -> bool:
    try:
        planner.PlannerInformationManifest(supplied=frozenset({key}))
    except ValueError as exc:
        assert "unknown key" in str(exc)
        return False
    return True


@pytest.mark.parametrize(
    ("key", "classification", "admitted"),
    (
        ("pipeline.current", InformationClass.PIPELINE_CURRENT, True),
        ("pipeline.full", InformationClass.PIPELINE_FULL, True),
        ("pipeline.authoring_document", InformationClass.PIPELINE_AUTHORING_DOCUMENT, True),
        ("pipeline.source", InformationClass.PIPELINE_SOURCE, True),
        ("pipeline.structure", InformationClass.PIPELINE_COMPONENT, True),
        ("catalog.selection", InformationClass.CATALOG_SELECTION, True),
        ("catalog.details.source", InformationClass.CATALOG_DETAILS_SOURCE, True),
        ("catalog.details.transform", InformationClass.CATALOG_DETAILS_TRANSFORM, False),
        ("catalog.inventory.transform", InformationClass.CATALOG_SELECTION, True),
        ("catalog.details.sink", InformationClass.CATALOG_DETAILS_SINK, True),
        ("model.catalog", InformationClass.MODEL_CATALOG, True),
        ("blob.index.session", InformationClass.BLOB_INDEX_SESSION, True),
        ("blob.index.composer", InformationClass.BLOB_INDEX_COMPOSER, True),
        ("secret.index", InformationClass.SECRET_INDEX, True),
        ("audit.info", InformationClass.AUDIT_INFO, True),
        ("expression.grammar", InformationClass.EXPRESSION_GRAMMAR, True),
        ("pipeline.preview", InformationClass.PIPELINE_PREVIEW, True),
        ("pipeline.diff", InformationClass.PIPELINE_DIFF, True),
    ),
)
def test_exact_information_key_classification_and_manifest_admission(key: str, classification: InformationClass, admitted: bool) -> None:
    assert planner._planner_information_class(key) is classification
    assert _manifest_admits(key) is admitted


@pytest.mark.parametrize(
    ("prefix", "classification"),
    (
        ("model.catalog.", InformationClass.MODEL_CATALOG),
        ("pipeline.component:", InformationClass.PIPELINE_COMPONENT),
        ("pipeline.field:", InformationClass.PIPELINE_COMPONENT),
        ("plugin.schema:", InformationClass.PLUGIN_SCHEMA),
        ("plugin.assistance:", InformationClass.PLUGIN_ASSISTANCE),
        ("blob.metadata:", InformationClass.BLOB_METADATA),
        ("blob.inspection:", InformationClass.BLOB_INSPECTION),
        ("blob.content:", InformationClass.BLOB_CONTENT),
        ("blob.attachment:", InformationClass.BLOB_CONTENT),
        ("secret.reference:", InformationClass.SECRET_REFERENCE),
        ("validation.code:", InformationClass.VALIDATION_CODE),
    ),
)
@pytest.mark.parametrize("suffix", ("", "fixture"), ids=("bare-prefix", "with-suffix"))
def test_information_prefix_classification_and_manifest_admission(prefix: str, classification: InformationClass, suffix: str) -> None:
    key = prefix + suffix
    assert planner._planner_information_class(key) is classification
    assert _manifest_admits(key)


def test_unknown_information_key_is_refused() -> None:
    key = "unregistered:fixture"
    with pytest.raises(AuditIntegrityError, match="unknown information class"):
        planner._planner_information_class(key)
    assert not _manifest_admits(key)


def test_manifest_uses_a_prefix_added_to_the_classifier(monkeypatch: pytest.MonkeyPatch) -> None:
    prefix = "synthetic.information:"
    key = prefix + "fixture"
    assert not _manifest_admits(key)
    monkeypatch.setattr(
        planner,
        "_PLANNER_INFORMATION_PREFIXES",
        (*planner._PLANNER_INFORMATION_PREFIXES, (prefix, InformationClass.MODEL_CATALOG)),
    )
    assert planner._planner_information_class(key) is InformationClass.MODEL_CATALOG
    assert _manifest_admits(key)
    assert not _manifest_admits("synthetic.information-typo:fixture")


_BLOB_ID = "00000000-0000-4000-8000-000000000001"


@pytest.mark.parametrize(
    ("tool", "arguments", "expected_keys"),
    (
        ("get_pipeline_state", {}, ("pipeline.full",)),
        ("get_pipeline_state", {"component": "set_pipeline_arguments"}, ("pipeline.authoring_document",)),
        ("get_pipeline_state", {"component": "SET_PIPELINE_ARGUMENTS"}, ("pipeline.component:SET_PIPELINE_ARGUMENTS",)),
        ("get_pipeline_state", {"component": " set_pipeline_arguments "}, ("pipeline.component: set_pipeline_arguments ",)),
        ("get_pipeline_state", {"component": "SOURCE"}, ("pipeline.component:SOURCE",)),
        ("get_pipeline_state", {"component": "set_pipeline_arguments", "since_start": True}, ("pipeline.diff",)),
        (
            "get_pipeline_state",
            {"component": "set_pipeline_arguments", "field_path": "/nodes"},
            ('pipeline.field:{"component":"set_pipeline_arguments","field_path":"/nodes"}',),
        ),
        ("get_pipeline_state", {"component": "source"}, ("pipeline.source",)),
        ("get_pipeline_state", {"component": "step"}, ("pipeline.component:step",)),
        (
            "get_pipeline_state",
            {"component": "step", "field_path": "options"},
            ('pipeline.field:{"component":"step","field_path":"options"}',),
        ),
        ("get_pipeline_state", {"since_start": True}, ("pipeline.diff",)),
        ("list_sources", {}, ("catalog.selection", "catalog.details.source")),
        ("list_transforms", {}, ("catalog.selection", "catalog.inventory.transform")),
        ("list_sinks", {}, ("catalog.selection", "catalog.details.sink")),
        ("get_plugin_schema", {"plugin_type": "transform", "name": "passthrough"}, ("plugin.schema:transform/passthrough",)),
        (
            "get_plugin_assistance",
            {"plugin_type": "transform", "plugin_name": "passthrough"},
            ("plugin.assistance:transform/passthrough:general",),
        ),
        ("explain_validation_error", {"error_code": "schema_contract_violation"}, ("validation.code:schema_contract_violation",)),
        ("list_models", {}, ("model.catalog.summary",)),
        ("list_models", {"provider": "openrouter/"}, ('model.catalog.list:["openrouter",50]',)),
        ("list_blobs", {}, ("blob.index.session",)),
        ("list_composer_blobs", {}, ("blob.index.composer",)),
        ("get_blob_metadata", {"blob_id": _BLOB_ID}, (f"blob.metadata:{_BLOB_ID}",)),
        ("inspect_source", {"blob_id": _BLOB_ID}, (f"blob.inspection:{_BLOB_ID}",)),
        ("get_blob_content", {"blob_id": _BLOB_ID}, (f'blob.content:["{_BLOB_ID}",0,null]',)),
        ("read_attachment", {"blob_id": _BLOB_ID}, (f'blob.attachment:["{_BLOB_ID}",null]',)),
        ("list_secret_refs", {}, ("secret.index",)),
        ("validate_secret_ref", {"name": "EXAMPLE"}, ("secret.reference:EXAMPLE",)),
        ("get_audit_info", {}, ("audit.info",)),
        ("get_expression_grammar", {}, ("expression.grammar",)),
        ("preview_pipeline", {}, ("pipeline.preview",)),
        ("diff_pipeline", {}, ("pipeline.diff",)),
        ("get_blob_metadata", {"blob_id": "not-a-uuid"}, ()),
        ("unregistered_tool", {}, ()),
    ),
)
def test_discovery_tool_information_keys_stay_manifest_admissible(
    tool: str, arguments: Mapping[str, str | bool], expected_keys: tuple[str, ...]
) -> None:
    call = planner._ParsedToolCall("information-fixture", tool, canonical_json(arguments), ReceivedToolArguments(arguments))
    keys = planner.planner_discovery_information_keys(call)

    assert keys == expected_keys
    manifest = planner.PlannerInformationManifest(supplied=frozenset()).with_result(keys, available=True)
    assert manifest.supplied == frozenset(expected_keys)


def test_a_blob_selector_that_is_no_text_names_no_known_blob() -> None:
    """The schema check of a received call stands before this function, so the case calls it directly."""
    assert planner._tool_information_keys("get_blob_metadata", ReceivedToolArguments({"blob_id": 5})) == ()
