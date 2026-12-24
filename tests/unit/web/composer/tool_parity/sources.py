"""Argument path specimens for the sources tool plane."""

from contextlib import ExitStack
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path

import pytest

from elspeth.contracts.composer_audit import SchemaViolation, SchemaViolationCode, ToolArgumentErrorCategory
from elspeth.web.composer.state import CompositionState, SourceSpec
from elspeth.web.composer.tools._common import ToolContext
from elspeth.web.composer.tools.declarations import GRAPH_EFFECTS, ToolEffects
from elspeth.web.sessions.engine import create_session_engine
from elspeth.web.sessions.models import blobs_table, sessions_table
from elspeth.web.sessions.schema import initialize_session_schema
from tests.fixtures.identities import ensure_test_identity
from tests.unit.web.composer.test_output_rejection_contracts import _context
from tests.unit.web.composer.test_tools import _blob_operation, _empty_state
from tests.unit.web.composer.tool_parity import (
    Admission,
    ExpectedOutcome,
    ParitySurface,
    PathOutcomes,
    ToolParityFixture,
    argument_paths,
    model_error,
)

_SESSION = "00000000-0000-4000-8000-000000000010"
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
    resources = ExitStack()
    request.addfinalizer(resources.close)
    engine = create_session_engine("sqlite:///:memory:")
    resources.callback(engine.dispose)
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
            path = storage / f"{blob_id}_{name}"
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
    authority, fence = resources.enter_context(_blob_operation(engine, _SESSION))
    return _empty_state(), _context(
        data_dir=str(root),
        session_id=_SESSION,
        session_engine=engine,
        session_operation_authority=authority,
        session_operation_context=fence,
    )


def _paths(
    name: str,
    *,
    argument: str,
    expected: str,
    violation: SchemaViolation,
    discovery: bool = False,
    schema_category: ToolArgumentErrorCategory = ToolArgumentErrorCategory.SCHEMA_SHAPE,
) -> dict[ParitySurface, PathOutcomes]:
    valid = ExpectedOutcome(True, Admission.MODEL_ADMITTED, ToolEffects() if discovery else GRAPH_EFFECTS, state_advanced=not discovery)
    return argument_paths(
        name,
        valid,
        model_error(argument, expected),
        discovery=discovery,
        schema_violation=violation,
        schema_category=schema_category,
    )


def _missing_field_paths(name: str, model: str, field: str, *, discovery: bool = False) -> dict[ParitySurface, PathOutcomes]:
    return _paths(
        name,
        argument=f"{name} arguments",
        expected=f"object conforming to {model}",
        violation=SchemaViolation((field,), SchemaViolationCode.MISSING),
        discovery=discovery,
    )


FIXTURES: tuple[ToolParityFixture, ...] = (
    ToolParityFixture(
        "list_sources",
        _paths(
            "list_sources",
            argument="tool arguments",
            expected=_GENERIC_EXPECTED,
            violation=SchemaViolation((), SchemaViolationCode.UNEXPECTED, remove_root_extras=True),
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
