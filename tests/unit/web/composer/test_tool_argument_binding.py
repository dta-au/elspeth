"""Unit coverage for the Composer tool argument boundary."""

from __future__ import annotations

import ast
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import replace
from pathlib import Path
from types import MappingProxyType

import pytest
from pydantic import BaseModel, ConfigDict, ValidationError, field_validator
from sqlalchemy import create_engine

from elspeth.contracts.composer_audit import SchemaViolation, SchemaViolationCode, ToolArgumentErrorCategory
from elspeth.contracts.errors import FrameworkBugError
from elspeth.contracts.freeze import deep_thaw
from elspeth.web.composer.protocol import (
    _SAFE_TOOL_ARGUMENT_NAMES,
    _TOOL_ARGUMENT_SCHEMA_EXPECTATIONS,
    ToolArgumentError,
)
from elspeth.web.composer.received_arguments import ReceivedToolArguments
from elspeth.web.composer.redaction import MANIFEST
from elspeth.web.composer.state import CompositionState
from elspeth.web.composer.tools import _dispatch
from elspeth.web.composer.tools import binding as binding_api
from elspeth.web.composer.tools import blobs as tool_blobs
from elspeth.web.composer.tools import generation as tool_generation
from elspeth.web.composer.tools import outputs as tool_outputs
from elspeth.web.composer.tools import reports as tool_reports
from elspeth.web.composer.tools import secrets as tool_secrets
from elspeth.web.composer.tools import sessions as tool_sessions
from elspeth.web.composer.tools import sources as tool_sources
from elspeth.web.composer.tools import transforms as tool_transforms
from elspeth.web.composer.tools._common import ToolContext, ToolResult, _discovery_result, _failure_result, _mutation_result
from elspeth.web.composer.tools._registry import _DECLARATIONS_BY_NAME, _REGISTERED_TOOLS
from elspeth.web.composer.tools.declarations import (
    GRAPH_EFFECTS,
    EffectDomain,
    ToolDeclaration,
    ToolEffects,
    ToolKind,
    derive_handler_map_for,
)
from elspeth.web.composer.tools.graph_mutation_responses import METADATA_UNCHANGED_MESSAGE
from elspeth_lints.core.ast_walker import iter_python_files
from tests.helpers import tool_calls
from tests.unit.web.composer.test_output_rejection_contracts import _context
from tests.unit.web.composer.test_tool_path_parity import FIXTURE_PLANES, FIXTURES
from tests.unit.web.composer.test_tools import _empty_state
from tests.unit.web.composer.tool_parity import ArgumentErrorFields, ParitySurface, ToolParityFixture


class _PositiveVersion(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    version: int = 1
    patch: dict[str, str] | None = None

    @field_validator("patch")
    @classmethod
    def allowed_patch(cls, patch: dict[str, str] | None) -> dict[str, str] | None:
        if patch == {"name": "rejected"}:
            raise ValueError("specimen rejected by model")
        return patch

    @field_validator("version")
    @classmethod
    def positive(cls, version: int) -> int:
        if version <= 0:
            raise ValueError("version must be positive")
        return version


def _read(arguments: _PositiveVersion, state: CompositionState, context: ToolContext) -> ToolResult:
    return _discovery_result(state, {"version": arguments.version})


def _write(arguments: _PositiveVersion, state: CompositionState, context: ToolContext) -> ToolResult:
    # An empty metadata patch still writes a version and reports no changed fields.
    return _mutation_result(
        replace(state, version=state.version + arguments.version),
        (),
        data={"changed_fields": [], "message": METADATA_UNCHANGED_MESSAGE},
    )


def _declared(binding: binding_api.ToolArgumentBinding, *, name: str = "list_sources") -> ToolDeclaration:
    original = _DECLARATIONS_BY_NAME[name]
    return ToolDeclaration(
        name=name,
        kind=original.kind,
        description=original.description,
        json_schema={"type": "object", "additionalProperties": False},
        binding=binding,
    )


def _invalid() -> dict[str, int]:
    return {"version": 0}


def test_default_validation_error_matches_shared_helper() -> None:
    from elspeth.web.composer.tools._common import _validate_mutation_arguments

    state, context = _empty_state(), _context()
    binding = binding_api.bind_arguments(_PositiveVersion, _read, label="set_pipeline arguments")
    with pytest.raises(ToolArgumentError) as baseline:
        _validate_mutation_arguments(_PositiveVersion, _invalid(), binding.label)
    with pytest.raises(ToolArgumentError) as actual:
        binding.admit("list_sources", ReceivedToolArguments(_invalid()), state, context, default_effects=ToolEffects())
    assert actual.value.args == baseline.value.args
    assert actual.value.category is ToolArgumentErrorCategory.MODEL_VALIDATION
    assert isinstance(actual.value.__cause__, ValidationError)
    assert actual.value.__cause__.errors(include_context=False) == baseline.value.__cause__.errors(include_context=False)


def test_custom_translation_receives_raw_validation_evidence() -> None:
    raw = _invalid()
    received = ReceivedToolArguments(raw)
    errors = []

    def translate(arguments: ReceivedToolArguments, error: ValidationError) -> ToolArgumentError:
        assert arguments is received
        assert isinstance(arguments.value, MappingProxyType)
        assert arguments.value == raw
        assert arguments.value is not raw
        errors.append(error)
        return ToolArgumentError(argument="mime_type", expected="a string", actual_type="int", code="semantic_rule")

    binding = binding_api.bind_arguments(_PositiveVersion, _read, label="create_blob arguments", translate=translate)
    with pytest.raises(ToolArgumentError) as actual:
        binding.admit("create_blob", received, _empty_state(), _context(), default_effects=ToolEffects())
    assert actual.value.argument == "mime_type"
    assert len(errors) == 1
    assert actual.value.__cause__ is errors[0]


def _refuse(state: CompositionState) -> ToolResult:
    return _failure_result(state, "Invalid specimen.", error_code="invalid_arguments")


@pytest.mark.parametrize("name", ["list_sources", "set_metadata"])
def test_execute_tool_rejects_draft_change_on_read_or_refusal(monkeypatch, name) -> None:
    state, context = _empty_state(), _context()

    def handle(model: _PositiveVersion, prior: CompositionState, ctx: ToolContext) -> ToolResult:
        changed = replace(prior, metadata=replace(prior.metadata, name="Unexpected edit"))
        return _read(model, changed, ctx) if name == "list_sources" else _refuse(changed)

    declaration = _declared(binding_api.bind_arguments(_PositiveVersion, handle, label=f"{name} arguments"), name=name)
    monkeypatch.setattr(_dispatch, "_lookup_tool_declaration", lambda name, **kwargs: declaration)
    with pytest.raises(FrameworkBugError, match=f"{name} changed the graph"):
        tool_calls.execute_tool(
            name, {} if name == "list_sources" else {"patch": {}}, state, context.catalog, plugin_snapshot=context.plugin_snapshot
        )


def test_model_failure_propagates_before_binding_and_effect_resolution() -> None:
    state, context = _empty_state(), _context()

    def unexpected_effects(model: _PositiveVersion) -> ToolEffects:
        pytest.fail("rejected model reached effect resolution")

    binding = binding_api.bind_arguments(_PositiveVersion, _write, label="set_metadata arguments", effects=unexpected_effects)
    received = ReceivedToolArguments(_invalid())
    with pytest.raises(ToolArgumentError) as admission:
        binding.admit("set_metadata", received, state, context, default_effects=GRAPH_EFFECTS)
    with pytest.raises(ToolArgumentError) as effects:
        binding.effects_of_received("set_metadata", received, default_effects=GRAPH_EFFECTS)
    for error in (admission.value, effects.value):
        assert error.code == "model_validation"
        assert error.category is ToolArgumentErrorCategory.MODEL_VALIDATION
        assert isinstance(error.__cause__, ValidationError)
        assert [issue["loc"] for issue in error.__cause__.errors()] == [("version",)]
    assert state.version == 1


def test_precondition_short_circuits_validation(monkeypatch: pytest.MonkeyPatch) -> None:
    state, context = _empty_state(), _context()
    refused = _refuse(state)

    def unexpected(*args, **kwargs):
        pytest.fail("precondition refusal attempted model admission")

    monkeypatch.setattr(_PositiveVersion, "model_validate", unexpected)
    binding = binding_api.bind_arguments(
        _PositiveVersion,
        _read,
        label="list_sources arguments",
        precondition=lambda prior, ctx: refused,
    )
    received = ReceivedToolArguments(_invalid())
    bound = binding.admit("list_sources", received, state, context, default_effects=GRAPH_EFFECTS)
    assert bound.tool_name == "list_sources"
    assert bound.arguments is None
    assert bound.effects == ToolEffects()
    assert bound.run(state, context) is refused
    assert binding.effects_of_received("list_sources", received, default_effects=GRAPH_EFFECTS) == GRAPH_EFFECTS


def test_received_evidence_is_frozen_detached_json_not_model_dump() -> None:
    raw = {"patch": {"name": "original"}}
    evidence = ReceivedToolArguments(raw)
    raw["patch"]["name"] = "changed after receipt"

    def handler(arguments: _PositiveVersion, received: ReceivedToolArguments, state: CompositionState, context: ToolContext) -> ToolResult:
        assert isinstance(arguments, _PositiveVersion)
        assert arguments.version == 1
        assert received is evidence
        assert isinstance(received.value, MappingProxyType)
        assert isinstance(received.value["patch"], MappingProxyType)
        assert deep_thaw(received.value) == {"patch": {"name": "original"}}
        assert "version" not in received.value
        assert arguments.patch == {"name": "original"}
        return _read(arguments, state, context)

    state, context = _empty_state(), _context()
    binding = binding_api.bind_arguments_with_received(_PositiveVersion, handler, label="set_pipeline arguments")
    bound = binding.admit("set_pipeline", evidence, state, context, default_effects=GRAPH_EFFECTS)
    assert bound.run(state, context).success


@pytest.mark.parametrize(
    ("kind", "blob_only", "expected"),
    [
        (ToolKind.DISCOVERY, False, ToolEffects()),
        (ToolKind.SECRET_DISCOVERY, False, ToolEffects()),
        (ToolKind.BLOB_DISCOVERY, False, ToolEffects()),
        (ToolKind.MUTATION, False, GRAPH_EFFECTS),
        (ToolKind.SECRET_MUTATION, False, GRAPH_EFFECTS),
        (ToolKind.BLOB_MUTATION, False, GRAPH_EFFECTS),
        (ToolKind.BLOB_MUTATION, True, ToolEffects((EffectDomain.BLOB_STORE,))),
    ],
)
def test_kind_default_resolves_without_admission(kind, blob_only, expected, monkeypatch: pytest.MonkeyPatch) -> None:
    binding = binding_api.bind_arguments(_PositiveVersion, _read, label="synthetic arguments")
    declaration = ToolDeclaration(
        name="synthetic",
        kind=kind,
        description="Synthetic tool.",
        json_schema={"type": "object", "additionalProperties": False},
        binding=binding,
        blob_store_only=blob_only,
    )
    assert declaration.binding is binding
    assert declaration.default_effects() == expected
    received = ReceivedToolArguments({})
    assert (
        binding.admit("synthetic", received, _empty_state(), _context(), default_effects=declaration.default_effects()).effects == expected
    )

    def unexpected(*args, **kwargs):
        pytest.fail("default effects attempted model admission")

    monkeypatch.setattr(_PositiveVersion, "model_validate", unexpected)
    assert declaration.resolve_effects(ReceivedToolArguments(_invalid())) == expected


def test_explicit_effects_use_the_admitted_model_and_reject_invalid() -> None:
    calls = []

    def effects(model: _PositiveVersion) -> ToolEffects:
        calls.append(model)
        return GRAPH_EFFECTS

    binding = binding_api.bind_arguments(_PositiveVersion, _write, label="set_pipeline arguments", effects=effects)
    state, context = _empty_state(), _context()
    received = ReceivedToolArguments({})
    declaration = _declared(binding, name="set_pipeline")
    assert declaration.resolve_effects(ReceivedToolArguments({})) == GRAPH_EFFECTS
    assert len(calls) == 1
    with pytest.raises(ToolArgumentError):
        declaration.resolve_effects(ReceivedToolArguments(_invalid()))
    assert len(calls) == 1
    bound = binding.admit("set_pipeline", received, state, context, default_effects=ToolEffects())
    assert bound.effects == GRAPH_EFFECTS
    assert len(calls) == 2
    assert calls[1] is bound.arguments


def test_declaration_requires_binding_at_construction() -> None:
    kwargs = {
        "name": "list_sources",
        "kind": ToolKind.DISCOVERY,
        "description": "Synthetic.",
        "json_schema": {"type": "object", "additionalProperties": False},
    }
    with pytest.raises(TypeError, match="binding"):
        ToolDeclaration(**kwargs)
    with pytest.raises(TypeError, match="binding"):
        ToolDeclaration(**kwargs, binding=None)


def test_kind_map_projects_declarations_without_replacing_their_bindings() -> None:
    registered = _DECLARATIONS_BY_NAME["list_sources"]
    binding = binding_api.bind_arguments(_PositiveVersion, _read, label="get_pipeline_state arguments")
    bound = _declared(binding, name="get_pipeline_state")
    targets = derive_handler_map_for((registered, bound), ToolKind.DISCOVERY)
    assert targets.keys() == {"list_sources", "get_pipeline_state"}
    assert targets["list_sources"] is registered
    assert targets["get_pipeline_state"] is bound
    assert bound.binding is binding


_EXECUTE_FLAGS = [
    (False, False, False),
    (False, False, True),
    (False, True, False),
    (False, True, True),
    (True, False, False),
    (True, False, True),
    (True, True, False),
    (True, True, True),
]


@pytest.mark.parametrize(("schema", "paths", "raised"), _EXECUTE_FLAGS)
def test_execute_tool_admits_once_with_each_flag_combination(monkeypatch, schema, paths, raised) -> None:
    state, context = _empty_state(), _context()
    built = _PositiveVersion.model_validate
    captured = []

    def validate(raw):
        admitted = built(raw)
        captured.append(admitted)
        return admitted

    handled = []

    def handle(model: _PositiveVersion, prior: CompositionState, ctx: ToolContext) -> ToolResult:
        handled.append(model)
        return _write(model, prior, ctx)

    monkeypatch.setattr(_PositiveVersion, "model_validate", validate)
    declaration = _declared(binding_api.bind_arguments(_PositiveVersion, handle, label="set_metadata arguments"), name="set_metadata")
    monkeypatch.setattr(_dispatch, "_lookup_tool_declaration", lambda name, **kwargs: declaration)
    result = tool_calls.execute_tool(
        "set_metadata",
        {"patch": {}},
        state,
        context.catalog,
        plugin_snapshot=context.plugin_snapshot,
        validate_arguments=schema,
        require_data_dir_for_paths=paths,
        raise_schema_argument_errors=raised,
    )
    assert result.success
    assert result.updated_state.version == state.version + 1
    assert len(captured) == len(handled) == 1
    assert isinstance(handled[0], _PositiveVersion)
    assert captured[0] is handled[0]
    assert context.catalog.mutation_epoch.value == 1


@pytest.mark.parametrize(("schema", "paths", "raised"), _EXECUTE_FLAGS)
def test_model_invalid_arguments_never_run_or_advance_state(monkeypatch, schema, paths, raised) -> None:
    def unexpected(*args):
        pytest.fail("rejected arguments entered the handler")

    declaration = _declared(binding_api.bind_arguments(_PositiveVersion, unexpected, label="set_metadata arguments"), name="set_metadata")
    monkeypatch.setattr(_dispatch, "_lookup_tool_declaration", lambda name, **kwargs: declaration)
    state, context = _empty_state(), _context()
    with pytest.raises(ToolArgumentError) as actual:
        tool_calls.execute_tool(
            "set_metadata",
            {"patch": {"name": "rejected"}},
            state,
            context.catalog,
            plugin_snapshot=context.plugin_snapshot,
            validate_arguments=schema,
            require_data_dir_for_paths=paths,
            raise_schema_argument_errors=raised,
        )
    assert actual.value.category is ToolArgumentErrorCategory.MODEL_VALIDATION
    assert state.version == 1
    assert context.catalog.mutation_epoch.value == 1


def test_precondition_failure_is_finalized_like_handler_failure(monkeypatch) -> None:
    state, context = _empty_state(), _context()
    refused = _refuse(state)
    declaration = _declared(
        binding_api.bind_arguments(_PositiveVersion, _write, label="set_metadata arguments", precondition=lambda *_: refused),
        name="set_metadata",
    )
    monkeypatch.setattr(_dispatch, "_lookup_tool_declaration", lambda name, **kwargs: declaration)
    result = tool_calls.execute_tool(
        "set_metadata",
        {"patch": {"name": "rejected"}},
        state,
        context.catalog,
        plugin_snapshot=context.plugin_snapshot,
        prior_validation=refused.validation,
    )
    assert not result.success
    assert result.validation.errors[0].error_code == refused.validation.errors[0].error_code
    assert refused._validation_snapshot_hash is None
    assert result._validation_snapshot_hash == context.plugin_snapshot.snapshot_hash
    assert result.updated_state is state
    assert context.catalog.mutation_epoch.value == 1


class _ReceivedDict(dict):
    pass


def test_discovery_rejects_a_non_object_before_admission(monkeypatch: pytest.MonkeyPatch) -> None:
    state, context = _empty_state(), _context()

    def no_admission(*args, **kwargs):
        pytest.fail("non-object discovery arguments reached binding admission")

    monkeypatch.setattr(binding_api.ToolArgumentBinding, "admit", no_admission)
    with pytest.raises(ToolArgumentError) as actual:
        tool_calls.execute_discovery_tool_with_context("list_sources", ReceivedToolArguments([]), state, context)
    assert actual.value.category is ToolArgumentErrorCategory.SCHEMA_SHAPE


@pytest.mark.parametrize("discovery", [False, True], ids=["direct", "discovery"])
def test_bound_dispatch_admits_once_with_frozen_evidence_and_a_fresh_thaw(monkeypatch, discovery: bool) -> None:
    state, context = _empty_state(), _context()
    raw = _ReceivedDict(patch={"name": "original"})
    received = []
    models = []
    parser_inputs = []
    original = _PositiveVersion.model_validate

    def validate(value):
        assert type(value) is dict
        assert value == raw
        assert value is not raw
        assert value["patch"] is not raw["patch"]
        parser_inputs.append(value)
        model = original(value)
        value["patch"]["name"] = "changed during admission"
        models.append(model)
        return model

    def handle(model: _PositiveVersion, arguments: ReceivedToolArguments, prior: CompositionState, ctx: ToolContext) -> ToolResult:
        assert isinstance(model, _PositiveVersion)
        assert len(models) == 1
        assert model is models[0]
        received.append(arguments)
        return _read(model, prior, ctx)

    monkeypatch.setattr(_PositiveVersion, "model_validate", validate)
    registration = _declared(binding_api.bind_arguments_with_received(_PositiveVersion, handle, label="list_sources arguments"))
    declaration = replace(
        registration,
        json_schema={"type": "object", "properties": {"patch": {"type": "object"}}, "additionalProperties": False},
    )
    monkeypatch.setattr(_dispatch, "_DISCOVERY_TOOLS", {**_dispatch._DISCOVERY_TOOLS, "list_sources": declaration})
    # Public schema validation uses the registry's advertised schema.
    monkeypatch.setattr(_dispatch, "_TOOL_SCHEMA_BY_NAME", {**_dispatch._TOOL_SCHEMA_BY_NAME, "list_sources": declaration.json_schema})
    if discovery:
        result = tool_calls.execute_discovery_tool_with_context("list_sources", raw, state, context)
    else:
        result = tool_calls.execute_tool("list_sources", raw, state, context.catalog, plugin_snapshot=context.plugin_snapshot)
    assert result.success
    assert len(models) == len(received) == len(parser_inputs) == 1
    frozen = received[0].value
    assert isinstance(frozen, MappingProxyType)
    assert isinstance(frozen["patch"], MappingProxyType)
    assert frozen["patch"] is not raw["patch"]
    assert deep_thaw(frozen) == raw == {"patch": {"name": "original"}}
    assert parser_inputs[0]["patch"] == {"name": "changed during admission"}
    assert "version" not in frozen


def test_call_declared_tool_uses_bound_model_admission(monkeypatch) -> None:
    from tests.helpers import composer_tool_calls

    state, context = _empty_state(), _context()
    assert composer_tool_calls.call_declared_tool("list_sources", {}, state, context).success
    declaration = _declared(binding_api.bind_arguments(_PositiveVersion, _read, label="list_sources arguments"))
    monkeypatch.setattr(composer_tool_calls, "_DECLARATIONS_BY_NAME", {"list_sources": declaration})
    assert composer_tool_calls.call_declared_tool("list_sources", {"version": 7}, state, context).data == {"version": 7}
    with pytest.raises(ToolArgumentError):
        composer_tool_calls.call_declared_tool("list_sources", _invalid(), state, context)


# Capture the labels independently of the declarations being migrated.
EXPECTED_LABELS: Mapping[str, str] = MappingProxyType(
    {
        "change_substring": "change_substring arguments",
        "clear_source": "clear_source arguments",
        "create_blob": "create_blob arguments",
        "delete_blob": "delete_blob arguments",
        "diff_pipeline": "diff_pipeline arguments",
        "explain_validation_error": "explain_validation_error arguments",
        "get_audit_info": "get_audit_info arguments",
        "get_blob_content": "get_blob_content arguments",
        "get_blob_metadata": "get_blob_metadata arguments",
        "get_expression_grammar": "get_expression_grammar arguments",
        "get_pipeline_state": "get_pipeline_state arguments",
        "get_plugin_assistance": "get_plugin_assistance arguments",
        "get_plugin_schema": "get_plugin_schema arguments",
        "inspect_prompt_targets": "inspect_prompt_targets arguments",
        "inspect_source": "inspect_source arguments",
        "list_blobs": "list_blobs arguments",
        "list_composer_blobs": "list_composer_blobs arguments",
        "list_models": "list_models arguments",
        "list_secret_refs": "list_secret_refs arguments",
        "list_sinks": "list_sinks arguments",
        "list_sources": "list_sources arguments",
        "list_transforms": "list_transforms arguments",
        "patch_node_options": "patch_node_options arguments",
        "patch_output_options": "patch_output_options arguments",
        "patch_source_options": "patch_source_options arguments",
        "preview_pipeline": "preview_pipeline arguments",
        "read_attachment": "read_attachment arguments",
        "remove_edge": "remove_edge arguments",
        "remove_node": "remove_node arguments",
        "remove_output": "remove_output arguments",
        "report_composer_bug": "report_composer_bug arguments",
        "set_metadata": "set_metadata arguments",
        "set_output": "set_output arguments",
        "set_pipeline": "set_pipeline arguments",
        "set_source": "set_source arguments",
        "set_source_from_blob": "set_source_from_blob arguments",
        "set_source_from_blobs": "set_source_from_blobs arguments",
        "splice_transform": "splice_transform arguments",
        "update_blob": "update_blob arguments",
        "upsert_edge": "upsert_edge arguments",
        "upsert_node": "upsert_node arguments",
        "validate_secret_ref": "validate_secret_ref arguments",
        "wire_blob_inline_ref": "wire_blob_inline_ref arguments",
        "wire_secret_ref": "wire_secret_ref arguments",
    }
)

# The binding translates an unsupported string separately from a wrong JSON type.
_CREATE_BLOB_MIME_EXPECTATION_INPUT = (
    "one of: application/json, application/jsonl, application/x-jsonlines, text/csv, text/jsonl, text/plain"
)


@pytest.mark.parametrize(
    ("mime_type", "baseline"),
    [
        (
            "application/unknown",
            ArgumentErrorFields(
                argument="mime_type",
                expected="one of: the allowed values",
                actual_type="str",
                category=ToolArgumentErrorCategory.MODEL_VALIDATION,
                code="model_validation",
            ),
        ),
        (
            5,
            ArgumentErrorFields(
                argument="create_blob arguments",
                expected="object conforming to CreateBlobArgumentsModel",
                actual_type="ValidationError",
                category=ToolArgumentErrorCategory.MODEL_VALIDATION,
                code="model_validation",
            ),
        ),
    ],
)
def test_create_blob_binding_translates_mime_diagnostics(mime_type: str | int, baseline: ArgumentErrorFields) -> None:
    if isinstance(mime_type, str):
        error = ToolArgumentError(
            argument="mime_type", expected=_CREATE_BLOB_MIME_EXPECTATION_INPUT, actual_type="str", code="model_validation"
        )
        assert error.expected == baseline.expected
    declaration = _DECLARATIONS_BY_NAME["create_blob"]
    received = ReceivedToolArguments({"filename": "a.txt", "content": "x", "mime_type": mime_type})
    engine = create_engine("sqlite://")
    try:
        context = _context(session_engine=engine, session_id="test-session", data_dir="test-data")
        with pytest.raises(ToolArgumentError) as caught:
            declaration.binding.admit("create_blob", received, _empty_state(), context, default_effects=declaration.default_effects())
    finally:
        engine.dispose()
    assert ArgumentErrorFields.from_error(caught.value) == baseline
    assert isinstance(caught.value.__cause__, ValidationError)
    assert [issue["loc"] for issue in caught.value.__cause__.errors()] == [("mime_type",)]


@pytest.mark.parametrize(
    ("name", "arguments", "violations"),
    [
        (
            "change_substring",
            {},
            (
                SchemaViolation(("target",), SchemaViolationCode.MISSING),
                SchemaViolation(("expected_sha256",), SchemaViolationCode.MISSING),
                SchemaViolation(("expected_state_id",), SchemaViolationCode.MISSING),
                SchemaViolation(("edits",), SchemaViolationCode.MISSING),
            ),
        ),
        ("inspect_prompt_targets", {}, (SchemaViolation(("node_id",), SchemaViolationCode.MISSING),)),
        (
            "create_blob",
            {"filename": "a.txt", "content": "x", "mime_type": "application/unknown"},
            (SchemaViolation(("mime_type",), SchemaViolationCode.INVALID_CHOICE),),
        ),
        (
            "create_blob",
            {"filename": "a.txt", "content": "x", "mime_type": 5},
            (
                SchemaViolation(("mime_type",), SchemaViolationCode.INVALID_TYPE),
                SchemaViolation(("mime_type",), SchemaViolationCode.INVALID_CHOICE),
            ),
        ),
    ],
)
def test_default_dispatch_reports_public_schema_errors(
    name: str, arguments: dict[str, object], violations: tuple[SchemaViolation, ...]
) -> None:
    state, context = _empty_state(), _context()
    before = state.to_dict()
    with pytest.raises(ToolArgumentError) as caught:
        tool_calls.execute_tool(name, arguments, state, context.catalog, plugin_snapshot=context.plugin_snapshot)
    assert caught.value.code == "schema_validation"
    assert caught.value.category is ToolArgumentErrorCategory.SCHEMA_SHAPE
    assert caught.value.schema_violations == violations
    assert state.to_dict() == before
    # Even a refused mutation invalidates cached verdicts. Discovery leaves them intact.
    assert context.catalog.mutation_epoch.value == (0 if name == "inspect_prompt_targets" else 1)


@pytest.mark.parametrize(
    ("name", "missing"),
    [("change_substring", ("target", "expected_sha256", "edits")), ("inspect_prompt_targets", ("node_id",))],
)
def test_registered_binding_propagates_missing_model_fields(name: str, missing: tuple[str, ...]) -> None:
    declaration = _DECLARATIONS_BY_NAME[name]
    with pytest.raises(ToolArgumentError) as caught:
        declaration.binding.admit(
            name, ReceivedToolArguments({}), _empty_state(), _context(), default_effects=declaration.default_effects()
        )
    assert caught.value.code == "model_validation"
    assert caught.value.category is ToolArgumentErrorCategory.MODEL_VALIDATION
    assert isinstance(caught.value.__cause__, ValidationError)
    assert [(issue["loc"], issue["type"]) for issue in caught.value.__cause__.errors()] == [((field,), "missing") for field in missing]


_MISSING_SAFE_LABELS = frozenset(
    {
        "change_substring arguments",
        "delete_blob arguments",
        "diff_pipeline arguments",
        "explain_validation_error arguments",
        "get_audit_info arguments",
        "get_blob_content arguments",
        "get_blob_metadata arguments",
        "get_expression_grammar arguments",
        "get_pipeline_state arguments",
        "get_plugin_assistance arguments",
        "get_plugin_schema arguments",
        "inspect_prompt_targets arguments",
        "list_blobs arguments",
        "list_composer_blobs arguments",
        "list_models arguments",
        "list_secret_refs arguments",
        "list_sinks arguments",
        "list_sources arguments",
        "list_transforms arguments",
        "preview_pipeline arguments",
        "read_attachment arguments",
        "set_source_from_blobs arguments",
        "wire_blob_inline_ref arguments",
    }
)
_MISSING_SCHEMA_EXPECTATIONS = _MISSING_SAFE_LABELS | {"clear_source arguments"}
_EXTRA_SAFE_LABELS = frozenset(
    {
        "affected_node_id",
        "composition_state_id",
        "content",
        "filename",
        "kind",
        "llm_draft",
        "mime_type",
        "name",
        "nodes[].options.prompt_template",
        "plugin",
        "request_interpretation_review arguments",
        "session_id",
        "source_name",
        "tool_name",
        "update_blob content",
        "user_term",
    }
)
_EXTRA_SCHEMA_EXPECTATIONS = frozenset({"request_interpretation_review arguments"})


def test_every_registered_declaration_is_bound() -> None:
    unbound = [
        declaration.name for declaration in _REGISTERED_TOOLS if not isinstance(declaration.binding, binding_api.ToolArgumentBinding)
    ]
    assert not unbound, f"Registered tools without an argument binding: {unbound}"


def test_every_registered_tool_has_one_parity_fixture_in_its_plane() -> None:
    fixture_names = [fixture.tool_name for fixture in FIXTURES]
    assert len(fixture_names) == len(set(fixture_names)), "A tool has more than one parity fixture."
    assert set(fixture_names) == {declaration.name for declaration in _REGISTERED_TOOLS}
    for plane, owners in zip(
        FIXTURE_PLANES,
        (tool_blobs, tool_sources, tool_sessions, tool_generation, tool_transforms, tool_outputs, tool_secrets, tool_reports),
        strict=True,
    ):
        assert {fixture.tool_name for fixture in plane.FIXTURES} == {declaration.name for declaration in owners.TOOLS_IN_MODULE}
        for fixture in plane.FIXTURES:
            paths = {ParitySurface.DIRECT, ParitySurface.AUDITED, ParitySurface.APPROVAL_REPLAY}
            if _DECLARATIONS_BY_NAME[fixture.tool_name].kind in {ToolKind.DISCOVERY, ToolKind.BLOB_DISCOVERY, ToolKind.SECRET_DISCOVERY}:
                paths.add(ParitySurface.DISCOVERY)
            assert fixture.paths.keys() == paths


@pytest.mark.parametrize("fixture", FIXTURES, ids=[spec.tool_name for spec in FIXTURES])
def test_registered_model_rejects_invalid_specimen_independently_of_schema(
    fixture: ToolParityFixture, request: pytest.FixtureRequest
) -> None:
    declaration = _DECLARATIONS_BY_NAME[fixture.tool_name]
    state, context = fixture.context_factory(request)
    with pytest.raises(ToolArgumentError) as caught:
        declaration.binding.admit(
            fixture.tool_name,
            ReceivedToolArguments(fixture.model_invalid_arguments),
            state,
            context,
            default_effects=declaration.default_effects(),
        )
    assert ArgumentErrorFields.from_error(caught.value) == fixture.paths[ParitySurface.DIRECT].binding_error
    assert isinstance(caught.value.__cause__, ValidationError)
    assert caught.value.__cause__.title == declaration.binding.model.__name__


def _assert_binding_labels(declarations: Iterable[ToolDeclaration]) -> None:
    for declaration in declarations:
        label = declaration.binding.label
        assert label == EXPECTED_LABELS[declaration.name]
        if label in _TOOL_ARGUMENT_SCHEMA_EXPECTATIONS:
            assert _TOOL_ARGUMENT_SCHEMA_EXPECTATIONS[label] == f"object conforming to {declaration.binding.model.__name__}"


def test_binding_labels_match_legacy_labels_and_protocol_gaps() -> None:
    assert EXPECTED_LABELS.keys() == {declaration.name for declaration in _REGISTERED_TOOLS}
    labels = set(EXPECTED_LABELS.values())
    assert labels - _SAFE_TOOL_ARGUMENT_NAMES == _MISSING_SAFE_LABELS
    assert _SAFE_TOOL_ARGUMENT_NAMES - labels == _EXTRA_SAFE_LABELS
    assert labels - _TOOL_ARGUMENT_SCHEMA_EXPECTATIONS.keys() == _MISSING_SCHEMA_EXPECTATIONS
    assert _TOOL_ARGUMENT_SCHEMA_EXPECTATIONS.keys() - labels == _EXTRA_SCHEMA_EXPECTATIONS
    _assert_binding_labels(_REGISTERED_TOOLS)


def _assert_redaction_model_identity(declarations: Iterable[ToolDeclaration]) -> None:
    for declaration in declarations:
        entry = MANIFEST.get(declaration.name)
        if entry is not None and entry.argument_model is not None:
            assert entry.argument_model is declaration.binding.model


def test_bound_model_is_the_redaction_model() -> None:
    _assert_redaction_model_identity(_REGISTERED_TOOLS)


_SRC = Path(__file__).resolve().parents[4] / "src" / "elspeth"
_EXPECTED_EXECUTE_TOOL_CALLS = Counter(
    {
        "web/sessions/routes/composer/proposals.py": 1,
        "web/composer/tool_batch.py": 2,
        "composer_mcp/server.py": 1,
    }
)


def _is_named(node: ast.expr, name: str) -> bool:
    return (isinstance(node, ast.Name) and node.id == name) or (isinstance(node, ast.Attribute) and node.attr == name)


def _execute_calls(tree: ast.AST) -> Iterable[ast.Call]:
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        if _is_named(node.func, "execute_tool") or (
            _is_named(node.func, "run_sync_in_worker") and node.args and _is_named(node.args[0], "execute_tool")
        ):
            yield node


def _assert_execute_call_flags(path: str, calls: Iterable[ast.Call]) -> int:
    count = 0
    for call in calls:
        assert any(
            kw.arg == "validate_arguments" and isinstance(kw.value, ast.Constant) and kw.value.value is True for kw in call.keywords
        ), f"{path}:{call.lineno} must pass validate_arguments=True"
        count += 1
    return count


def test_production_execute_tool_callers_enable_schema_validation() -> None:
    measured: Counter[str] = Counter()
    for source in iter_python_files(_SRC):
        relative = source.relative_to(_SRC).as_posix()
        count = _assert_execute_call_flags(relative, _execute_calls(ast.parse(source.read_text())))
        if count:
            measured[relative] = count
    assert measured == _EXPECTED_EXECUTE_TOOL_CALLS


@pytest.mark.parametrize("raise_schema_error", [False, True])
def test_schema_refusal_precedes_bound_admission(monkeypatch: pytest.MonkeyPatch, raise_schema_error: bool) -> None:
    def no_admission(*args, **kwargs):
        pytest.fail("schema-invalid call reached binding admission")

    state, context = _empty_state(), _context()
    declaration = _declared(binding_api.bind_arguments(_PositiveVersion, _write, label="set_metadata arguments"), name="set_metadata")
    monkeypatch.setattr(_dispatch, "_lookup_tool_declaration", lambda name, **kwargs: declaration)
    monkeypatch.setattr(binding_api.ToolArgumentBinding, "admit", no_admission)
    if raise_schema_error:
        with pytest.raises(ToolArgumentError) as actual:
            tool_calls.execute_tool(
                "set_metadata",
                {},
                state,
                context.catalog,
                plugin_snapshot=context.plugin_snapshot,
                raise_schema_argument_errors=True,
            )
        assert actual.value.category is ToolArgumentErrorCategory.SCHEMA_SHAPE
    else:
        result = tool_calls.execute_tool(
            "set_metadata",
            {},
            state,
            context.catalog,
            plugin_snapshot=context.plugin_snapshot,
            validate_arguments=True,
        )
        assert not result.success
        assert result.updated_state is state
    assert context.catalog.mutation_epoch.value == 1


@pytest.mark.parametrize("writes_graph", [False, True])
def test_bound_effects_reach_interpretation_gate(monkeypatch: pytest.MonkeyPatch, writes_graph: bool) -> None:
    state, context = _empty_state(), _context()
    expected = ToolEffects((EffectDomain.BLOB_STORE,))

    def handle(model: _PositiveVersion, prior: CompositionState, ctx: ToolContext) -> ToolResult:
        if writes_graph:
            return _write(model, prior, ctx)
        return _mutation_result(prior, (), data={"changed_fields": [], "message": METADATA_UNCHANGED_MESSAGE})

    declaration = _declared(
        binding_api.bind_arguments(_PositiveVersion, handle, label="set_metadata arguments", effects=lambda _: expected),
        name="set_metadata",
    )
    monkeypatch.setattr(_dispatch, "_lookup_tool_declaration", lambda name, **kwargs: declaration)
    gate = _dispatch._enforce_composition_interpretation_gate
    observed = []

    def observe(result, *, tool_name, effects, prior_state, catalog):
        assert tool_name == "set_metadata"
        assert prior_state is state
        assert catalog is context.catalog
        observed.append(effects)
        return gate(result, tool_name=tool_name, effects=effects, prior_state=prior_state, catalog=catalog)

    monkeypatch.setattr(_dispatch, "_enforce_composition_interpretation_gate", observe)
    if writes_graph:
        with pytest.raises(FrameworkBugError, match="set_metadata changed the graph"):
            tool_calls.execute_tool("set_metadata", {"patch": {}}, state, context.catalog, plugin_snapshot=context.plugin_snapshot)
        assert not observed
        return
    result = tool_calls.execute_tool("set_metadata", {"patch": {}}, state, context.catalog, plugin_snapshot=context.plugin_snapshot)
    assert result.success
    assert result.updated_state is state
    assert observed == [expected]
