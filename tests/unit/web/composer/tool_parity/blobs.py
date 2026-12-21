"""Argument path specimens for the blobs tool plane."""

from __future__ import annotations

from contextlib import ExitStack
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path

import pytest

from elspeth.contracts.composer_audit import ToolArgumentErrorCategory
from elspeth.web.composer.protocol import SchemaViolation, SchemaViolationCode
from elspeth.web.composer.state import CompositionState
from elspeth.web.composer.tools._common import ToolContext
from elspeth.web.composer.tools.declarations import GRAPH_EFFECTS, EffectDomain, ToolEffects
from elspeth.web.sessions.models import blobs_table
from tests.unit.web.composer.test_set_pipeline_candidate import _trained_context
from tests.unit.web.composer.test_tools import _blob_operation, _empty_state, _insert_user_message, _session_engine_with_session
from tests.unit.web.composer.tool_parity import (
    Admission,
    ArgumentErrorFields,
    ExpectedOutcome,
    ParitySurface,
    PathOutcomes,
    ToolParityFixture,
)

_BLOB_ID = "00000000-0000-4000-8000-000000000001"
_MISSING_BLOB_ID = "00000000-0000-4000-8000-000000000002"
_BLOB_SELECTOR: dict[str, object] = {"blob_id": _BLOB_ID}
_NEW_BLOB: dict[str, object] = {"filename": "new.txt", "mime_type": "text/plain", "content": "new text"}
_BLOB_EFFECTS = ToolEffects((EffectDomain.BLOB_STORE,))
_GENERIC_DIAGNOSTIC = ("tool arguments", "an object conforming to the declared argument schema")
_EXTRA_PROPERTY = SchemaViolation((), SchemaViolationCode.UNEXPECTED)


def blob_context(request: pytest.FixtureRequest) -> tuple[CompositionState, ToolContext]:
    data_dir: Path = request.getfixturevalue("tmp_path")
    resources = ExitStack()
    request.addfinalizer(resources.close)
    engine, session_id = _session_engine_with_session()
    resources.callback(engine.dispose)
    contents = b"original text"
    storage = data_dir / "blobs" / session_id / f"{_BLOB_ID}_original.txt"
    storage.parent.mkdir(parents=True)
    storage.write_bytes(contents)
    with engine.begin() as conn:
        conn.execute(
            blobs_table.insert().values(
                id=_BLOB_ID,
                session_id=session_id,
                filename="original.txt",
                mime_type="text/plain",
                size_bytes=len(contents),
                content_hash=sha256(contents).hexdigest(),
                storage_path=str(storage),
                created_at=datetime.now(UTC),
                created_by="user",
                status="ready",
            )
        )
    message_id = _insert_user_message(engine, session_id, "Check the document.")
    authority, fence = resources.enter_context(_blob_operation(engine, session_id))
    return _empty_state(), _trained_context(
        data_dir=data_dir,
        session_engine=engine,
        session_id=session_id,
        session_operation_authority=authority,
        session_operation_context=fence,
        user_message_id=message_id,
        composer_model_identifier="test-model",
        composer_model_version="test-version",
        composer_provider="test-provider",
        composer_skill_hash="a" * 64,
        tool_arguments_hash="b" * 64,
    )


def model_error(argument: str, expected: str, *, actual_type: str = "ValidationError") -> ArgumentErrorFields:
    return ArgumentErrorFields(argument, expected, actual_type, ToolArgumentErrorCategory.MODEL_VALIDATION)


def argument_paths(
    valid: ExpectedOutcome,
    diagnostic: ArgumentErrorFields,
    *,
    discovery: bool = False,
    schema_violation: SchemaViolation | None = _EXTRA_PROPERTY,
    schema_diagnostic: tuple[str, str] | None = None,
) -> dict[ParitySurface, PathOutcomes]:
    model_rejection = ExpectedOutcome(False, Admission.MODEL_REJECTED, None, argument_error=diagnostic)
    direct = PathOutcomes(valid, model_rejection)
    paths = {ParitySurface.DIRECT: direct}
    if schema_violation is None:
        schema_paths = {ParitySurface.AUDITED: direct, ParitySurface.APPROVAL_REPLAY: direct}
        if discovery:
            schema_paths[ParitySurface.DISCOVERY] = direct
    else:
        label, expected = schema_diagnostic or (diagnostic.argument, diagnostic.expected)
        schema = ExpectedOutcome(
            False,
            Admission.NOT_REACHED,
            None,
            argument_error=ArgumentErrorFields(
                label,
                expected,
                "invalid_schema",
                ToolArgumentErrorCategory.SCHEMA_SHAPE,
                "SCHEMA_VALIDATION",
                (schema_violation,),
            ),
        )
        schema_paths = {
            ParitySurface.AUDITED: PathOutcomes(valid, schema),
            ParitySurface.APPROVAL_REPLAY: PathOutcomes(valid, ExpectedOutcome(False, Admission.NOT_REACHED, None)),
        }
        if discovery:
            schema_paths[ParitySurface.DISCOVERY] = PathOutcomes(valid, schema)
    paths.update(schema_paths)
    return paths


def _blob_fixture(
    name: str,
    arguments: dict[str, object],
    *,
    outcome: ExpectedOutcome,
    model_name: str | None = None,
    invalid: dict[str, object] | None = None,
    diagnostic: ArgumentErrorFields | None = None,
    schema_violation: SchemaViolation | None = _EXTRA_PROPERTY,
) -> ToolParityFixture:
    label, expected = _GENERIC_DIAGNOSTIC if model_name is None else (f"{name} arguments", f"object conforming to {model_name}")
    return ToolParityFixture(
        name,
        argument_paths(
            outcome,
            diagnostic or model_error(label, expected),
            discovery=outcome.effects == ToolEffects(),
            schema_violation=schema_violation,
            schema_diagnostic=(label, expected),
        ),
        blob_context,
        arguments,
        {**arguments, "extra": True} if invalid is None else invalid,
    )


_DISCOVERY_SUCCESS = ExpectedOutcome(True, Admission.MODEL_ADMITTED, ToolEffects())
_WRITE_SUCCESS = ExpectedOutcome(True, Admission.MODEL_ADMITTED, _BLOB_EFFECTS)

FIXTURES: tuple[ToolParityFixture, ...] = (
    _blob_fixture("list_blobs", {}, outcome=_DISCOVERY_SUCCESS),
    _blob_fixture("list_composer_blobs", {}, outcome=_DISCOVERY_SUCCESS),
    _blob_fixture("get_blob_metadata", _BLOB_SELECTOR, outcome=_DISCOVERY_SUCCESS),
    _blob_fixture(
        "get_blob_content",
        _BLOB_SELECTOR,
        outcome=_DISCOVERY_SUCCESS,
        invalid={**_BLOB_SELECTOR, "offset_chars": 1},
        schema_violation=None,
    ),
    _blob_fixture("read_attachment", _BLOB_SELECTOR, outcome=_DISCOVERY_SUCCESS),
    _blob_fixture(
        "create_blob",
        _NEW_BLOB,
        outcome=_WRITE_SUCCESS,
        model_name="CreateBlobArgumentsModel",
        invalid={**_NEW_BLOB, "mime_type": "application/unknown"},
        diagnostic=model_error("mime_type", "one of: the allowed values", actual_type="str"),
        schema_violation=SchemaViolation(("mime_type",), SchemaViolationCode.INVALID_CHOICE),
    ),
    _blob_fixture(
        "update_blob", {**_BLOB_SELECTOR, "content": "replacement text"}, outcome=_WRITE_SUCCESS, model_name="UpdateBlobArgumentsModel"
    ),
    _blob_fixture("delete_blob", _BLOB_SELECTOR, outcome=_WRITE_SUCCESS),
    _blob_fixture(
        "wire_blob_inline_ref",
        {"blob_id": _MISSING_BLOB_ID, "field_path": "source.options.prompt"},
        outcome=ExpectedOutcome(
            False,
            Admission.MODEL_ADMITTED,
            GRAPH_EFFECTS,
            error_code="inline_blob_missing",
            error_message=f"Blob '{_MISSING_BLOB_ID}' not found.",
        ),
    ),
)
