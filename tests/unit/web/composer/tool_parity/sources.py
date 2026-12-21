"""Argument path specimens for the sources tool plane."""

from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path

import pytest

from elspeth.contracts.composer_audit import ToolArgumentErrorCategory
from elspeth.web.composer.protocol import SchemaViolation, SchemaViolationCode
from elspeth.web.composer.state import CompositionState, SourceSpec
from elspeth.web.composer.tools._common import ToolContext
from elspeth.web.composer.tools.declarations import GRAPH_EFFECTS, ToolEffects
from elspeth.web.sessions.engine import create_session_engine
from elspeth.web.sessions.models import blobs_table, sessions_table
from elspeth.web.sessions.schema import initialize_session_schema
from tests.fixtures.identities import ensure_test_identity
from tests.unit.web.composer.test_output_rejection_contracts import _context
from tests.unit.web.composer.test_tools import _empty_state
from tests.unit.web.composer.tool_parity import (
    Admission,
    ArgumentErrorFields,
    ExpectedOutcome,
    ParitySurface,
    PathOutcomes,
    ToolParityFixture,
)

_SESSION = "test-session"
_CSV_ID = "00000000-0000-4000-8000-000000000001"
_PNG_ID = "00000000-0000-4000-8000-000000000002"
_OPTIONS = {"path": f"blobs/{_SESSION}/source.csv", "schema": {"mode": "observed"}}
_GENERIC_EXPECTED = "an object conforming to the declared argument schema"


def _plain(request: pytest.FixtureRequest) -> tuple[CompositionState, ToolContext]:
    return _empty_state(), _context(data_dir=str(request.getfixturevalue("tmp_path")), session_id=_SESSION)


def _existing(request: pytest.FixtureRequest) -> tuple[CompositionState, ToolContext]:
    state, context = _plain(request)
    return state.with_named_source("source", SourceSpec("csv", "out", _OPTIONS, on_validation_failure="discard")), context


def _with_blobs(request: pytest.FixtureRequest) -> tuple[CompositionState, ToolContext]:
    root: Path = request.getfixturevalue("tmp_path")
    storage = root / "blobs" / _SESSION
    storage.mkdir(parents=True)
    engine = create_session_engine("sqlite:///:memory:")
    request.addfinalizer(engine.dispose)
    initialize_session_schema(engine)
    now = datetime.now(UTC)
    with engine.begin() as conn:
        ensure_test_identity(conn, identity_id="alice")
        conn.execute(
            sessions_table.insert().values(
                id=_SESSION, user_id="alice", auth_provider_type="local", title="Parity", created_at=now, updated_at=now
            )
        )
        for blob_id, name, mime, content in (
            (_CSV_ID, "source.csv", "text/csv", b"value\n123\n"),
            (_PNG_ID, "page.png", "image/png", b"\x89PNG\r\n\x1a\n" + b"\x00" * 16),
        ):
            path = storage / name
            path.write_bytes(content)
            conn.execute(
                blobs_table.insert().values(
                    id=blob_id,
                    session_id=_SESSION,
                    filename=name,
                    mime_type=mime,
                    size_bytes=len(content),
                    content_hash=sha256(content).hexdigest(),
                    storage_path=str(path),
                    created_at=now,
                    created_by="user",
                )
            )
    return _empty_state(), _context(data_dir=str(root), session_id=_SESSION, session_engine=engine)


def _paths(
    name: str,
    *,
    argument: str,
    expected: str,
    violation: SchemaViolation,
    replay_reason: str,
    discovery: bool = False,
    schema_category: ToolArgumentErrorCategory = ToolArgumentErrorCategory.SCHEMA_SHAPE,
) -> dict[ParitySurface, PathOutcomes]:
    valid = ExpectedOutcome(True, Admission.MODEL_ADMITTED, ToolEffects() if discovery else GRAPH_EFFECTS, state_advanced=not discovery)
    model_error = ExpectedOutcome(
        False,
        Admission.MODEL_REJECTED,
        None,
        argument_error=ArgumentErrorFields(argument, expected, "ValidationError", ToolArgumentErrorCategory.MODEL_VALIDATION),
    )
    schema_error = ExpectedOutcome(
        False,
        Admission.NOT_REACHED,
        None,
        argument_error=ArgumentErrorFields(argument, expected, "invalid_schema", schema_category, "schema_validation", (violation,)),
    )
    replay_refusal = ExpectedOutcome(
        False, Admission.NOT_REACHED, None, error_message=f"Invalid arguments for tool '{name}': {replay_reason}."
    )
    paths = {
        ParitySurface.DIRECT: PathOutcomes(valid, model_error),
        ParitySurface.AUDITED: PathOutcomes(valid, schema_error),
        ParitySurface.APPROVAL_REPLAY: PathOutcomes(valid, replay_refusal),
    }
    if discovery:
        paths[ParitySurface.DISCOVERY] = PathOutcomes(valid, schema_error)
    return paths


def _missing_field_paths(name: str, model: str, field: str, *, discovery: bool = False) -> dict[ParitySurface, PathOutcomes]:
    return _paths(
        name,
        argument=f"{name} arguments",
        expected=f"object conforming to {model}",
        violation=SchemaViolation((field,), SchemaViolationCode.MISSING),
        replay_reason=f"arguments.{field} is missing required property",
        discovery=discovery,
    )


FIXTURES: tuple[ToolParityFixture, ...] = (
    ToolParityFixture(
        "list_sources",
        _paths(
            "list_sources",
            argument="tool arguments",
            expected=_GENERIC_EXPECTED,
            violation=SchemaViolation((), SchemaViolationCode.UNEXPECTED),
            replay_reason="arguments contains unsupported properties",
            discovery=True,
        ),
        _plain,
        {},
        {"unexpected": True},
    ),
    ToolParityFixture(
        "set_source",
        _missing_field_paths("set_source", "SetSourceArgumentsModel", "options"),
        _plain,
        {"plugin": "csv", "on_success": "out", "options": _OPTIONS, "on_validation_failure": "discard"},
        {"plugin": "csv", "on_success": "out"},
    ),
    ToolParityFixture(
        "patch_source_options",
        _missing_field_paths("patch_source_options", "PatchSourceOptionsArgumentsModel", "patch"),
        _existing,
        {"patch": {"encoding": "utf-8-sig"}},
        {},
    ),
    ToolParityFixture(
        "clear_source",
        _paths(
            "clear_source",
            argument="clear_source arguments",
            expected=_GENERIC_EXPECTED,
            violation=SchemaViolation(("source_name",), SchemaViolationCode.OUT_OF_BOUNDS),
            replay_reason="arguments.source_name violates schema rule 'minLength'",
            schema_category=ToolArgumentErrorCategory.SCHEMA_BOUND,
        ),
        _existing,
        {},
        {"source_name": ""},
    ),
    ToolParityFixture(
        "set_source_from_blob",
        _missing_field_paths("set_source_from_blob", "SetSourceFromBlobArgumentsModel", "blob_id"),
        _with_blobs,
        {"blob_id": _CSV_ID, "on_success": "out", "options": {"schema": {"mode": "observed"}}, "on_validation_failure": "discard"},
        {"on_success": "out"},
    ),
    ToolParityFixture(
        "set_source_from_blobs",
        _paths(
            "set_source_from_blobs",
            argument="tool arguments",
            expected=_GENERIC_EXPECTED,
            violation=SchemaViolation(("blob_ids",), SchemaViolationCode.OUT_OF_BOUNDS),
            replay_reason="arguments.blob_ids violates schema rule 'minItems'",
        ),
        _with_blobs,
        {"blob_ids": [_PNG_ID], "on_success": "out", "on_validation_failure": "discard"},
        {"blob_ids": [], "on_success": "out"},
    ),
    ToolParityFixture(
        "inspect_source",
        _missing_field_paths("inspect_source", "InspectSourceArgumentsModel", "blob_id", discovery=True),
        _with_blobs,
        {"blob_id": _CSV_ID},
        {},
    ),
)
