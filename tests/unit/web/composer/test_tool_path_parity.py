"""Drive the real synchronous dispatch paths for each declared specimen."""

from __future__ import annotations

from copy import deepcopy

import pytest
from pydantic import BaseModel

from elspeth.contracts.composer_effect_receipts import ComposerToolCall
from elspeth.contracts.freeze import deep_thaw
from elspeth.web.composer.protocol import ToolArgumentError
from elspeth.web.composer.received_arguments import ReceivedToolArguments
from elspeth.web.composer.state import CompositionState
from elspeth.web.composer.tools._common import ToolContext, ToolResult
from elspeth.web.composer.tools._registry import _DECLARATIONS_BY_NAME
from elspeth.web.composer.tools.binding import BoundToolCall, ToolArgumentBinding
from elspeth.web.composer.tools.declarations import ToolEffects
from tests.helpers.composer_effect_origins import effect_binder
from tests.helpers.tool_calls import execute_discovery_tool_with_context, execute_tool
from tests.unit.web.composer.tool_parity import (
    Admission,
    ArgumentErrorFields,
    ParitySurface,
    ToolParityFixture,
    blobs,
    generation,
    outputs,
    reports,
    secrets,
    sessions,
    sources,
    transforms,
)

FIXTURE_PLANES = (blobs, sources, sessions, generation, transforms, outputs, secrets, reports)
FIXTURES = tuple(fixture for plane in FIXTURE_PLANES for fixture in plane.FIXTURES)


def _execute(
    tool_name: str,
    arguments: dict[str, object],
    path: ParitySurface,
    state: CompositionState,
    context: ToolContext,
) -> ToolResult:
    if path == ParitySurface.DISCOVERY:
        return execute_discovery_tool_with_context(tool_name, arguments, state, context)
    flags: dict[str, bool] = {}
    if path in (ParitySurface.APPROVAL_REPLAY, ParitySurface.AUDITED):
        flags.update(validate_arguments=True, require_data_dir_for_paths=True)
    if path == ParitySurface.AUDITED:
        flags["raise_schema_argument_errors"] = True
    origin = context.effect_origin
    if type(origin) is ComposerToolCall:

        def bound_origin() -> ComposerToolCall:
            return origin

        binder = bound_origin
    elif origin is None:
        binder = effect_binder(context.session_engine, context.session_operation_context, tool_name, context.user_message_id)
    else:
        binder = origin
    return execute_tool(
        tool_name,
        arguments,
        state,
        context.catalog,
        plugin_snapshot=context.plugin_snapshot,
        data_dir=context.data_dir,
        session_engine=context.session_engine,
        session_id=context.session_id,
        current_state_id=context.current_state_id,
        session_operation_context=context.session_operation_context,
        session_operation_authority=context.session_operation_authority,
        secret_service=context.secret_service,
        secret_wiring_policy=context.secret_wiring_policy,
        user_id=context.user_id,
        baseline=context.baseline,
        baseline_kind=context.baseline_kind,
        prior_validation=context.current_validation,
        runtime_preflight=context.runtime_preflight,
        structural_preflight=context.structural_preflight,
        max_blob_storage_per_session_bytes=context.max_blob_storage_per_session_bytes,
        user_message_id=context.user_message_id,
        user_message_content=context.user_message_content,
        composer_model_identifier=context.composer_model_identifier,
        composer_model_version=context.composer_model_version,
        composer_provider=context.composer_provider,
        composer_skill_hash=context.composer_skill_hash,
        tool_arguments_hash=context.tool_arguments_hash,
        reviewed_source_authority=context.reviewed_source_authority,
        effect_origin=binder,
        mcp_root_authority=context.mcp_root_authority,
        **flags,
    )


def run_parity_case(
    fixture: ToolParityFixture,
    path: ParitySurface,
    *,
    valid: bool,
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Check the public path, model admission, and bound effects together."""
    name = fixture.tool_name
    declaration = _DECLARATIONS_BY_NAME[name]
    binding = declaration.binding
    state, context = fixture.context_factory(request)
    arguments = deepcopy(fixture.valid_arguments if valid else fixture.model_invalid_arguments)
    outcomes = fixture.paths[path]
    expected = outcomes.valid if valid else outcomes.invalid

    calls: list[str] = []
    admissions: list[BoundToolCall] = []
    parser_calls = 0
    models: list[BaseModel] = []
    with monkeypatch.context() as spy:
        original_admit = ToolArgumentBinding.admit
        original_validate = binding.model.model_validate

        def observe_admit(self, tool_name, received: ReceivedToolArguments, prior, ctx, *, default_effects):
            if self is binding:
                calls.append(tool_name)
                assert received.value is not arguments
                assert deep_thaw(received.value) == arguments
            admitted = original_admit(self, tool_name, received, prior, ctx, default_effects=default_effects)
            if self is binding:
                admissions.append(admitted)
            return admitted

        def observe_model(raw, *args, **kwargs):
            nonlocal parser_calls
            parser_calls += 1
            assert type(raw) is dict
            assert raw is not arguments
            assert raw == arguments
            model = original_validate(raw, *args, **kwargs)
            models.append(model)
            return model

        spy.setattr(ToolArgumentBinding, "admit", observe_admit)
        spy.setattr(binding.model, "model_validate", observe_model)

        if expected.argument_error is not None:
            with pytest.raises(ToolArgumentError) as caught:
                _execute(name, arguments, path, state, context)
            assert ArgumentErrorFields.from_error(caught.value) == expected.argument_error
            assert not expected.success and not expected.state_advanced and expected.error_code is None
        else:
            result = _execute(name, arguments, path, state, context)
            assert result.success is expected.success
            if expected.state_advanced:
                assert result.updated_state.version > state.version
            else:
                assert result.updated_state is state
            if not result.success:
                entry = result.validation.errors[0]
                assert entry.error_code == expected.error_code
                if expected.error_message is not None:
                    assert entry.message == expected.error_message

    assert calls == ([] if expected.admission is Admission.NOT_REACHED else [name])
    assert parser_calls == int(expected.admission in (Admission.MODEL_ADMITTED, Admission.MODEL_REJECTED))
    bound: BoundToolCall | None = None
    match expected.admission:
        case Admission.MODEL_ADMITTED:
            assert len(admissions) == len(models) == 1
            candidate = admissions[0]
            assert isinstance(candidate.arguments, binding.model)
            assert candidate.arguments is models[0]
            bound = candidate
        case Admission.MODEL_REJECTED:
            assert not models
            if expected.argument_error is not None:
                assert not admissions
            else:
                assert len(admissions) == 1
                candidate = admissions[0]
                assert candidate.arguments is None
                bound = candidate
        case Admission.PRECONDITION_REFUSAL:
            assert len(admissions) == 1
            assert not models
            bound = admissions[0]
            assert bound.arguments is None
            assert bound.effects == ToolEffects()
        case Admission.NOT_REACHED:
            assert not admissions
    if bound is not None:
        assert bound.tool_name == name
    assert (bound.effects if bound is not None else None) == expected.effects


@pytest.mark.parametrize(
    ("fixture", "path", "valid"),
    [
        # The dictionary constructs equal surface values independently of the fixture constants.
        pytest.param(
            fixture, ParitySurface(path.path, path.carrier), valid, id=f"{fixture.tool_name}-{path}-{'valid' if valid else 'invalid'}"
        )
        for fixture in FIXTURES
        for path in fixture.paths
        for valid in (True, False)
    ],
)
def test_tool_path_parity(
    fixture: ToolParityFixture,
    path: ParitySurface,
    valid: bool,
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run_parity_case(fixture, path, valid=valid, request=request, monkeypatch=monkeypatch)
