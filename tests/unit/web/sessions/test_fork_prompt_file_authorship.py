"""Session copies preserve a prompt file's original authorship."""

from __future__ import annotations

from pathlib import Path
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select

from elspeth.contracts.composer_effect_receipts import SnapshotImport, UserRequest
from elspeth.contracts.enums import CreationModality
from elspeth.contracts.session_operation import SessionOperationKind
from elspeth.web.composer.advisor_prompt_files import advisor_prompt_file_author
from elspeth.web.sessions.models import blobs_table
from elspeth.web.shareable_reviews.importer import shared_import_description
from tests.helpers.session_fences import fenced_operation_context
from tests.unit.web.sessions.test_import_source_binding_prompt_file import (
    CSV,
    INLINE_SYSTEM,
    PROMPT_SLOT,
    SINK_BINDING,
    _Env,
    _yaml,
)


async def _write_prompt(
    env: _Env,
    session_id: UUID,
    *,
    filename: str,
    description: str,
    imported: bool,
) -> object:
    with fenced_operation_context(
        env.service._engine,
        str(session_id),
        operation_kind=SessionOperationKind.CREATE,
    ) as context:
        return await env.blobs.create_blob(
            session_id,
            filename,
            b"Say hello politely.\n",
            "text/plain",
            source_description=description,
            session_operation_context=context,
            origin=SnapshotImport() if imported else UserRequest(),
        )


def _prompt_row(env: _Env, session_id: UUID, filename: str) -> object:
    with env.service._engine.connect() as connection:
        rows = connection.execute(
            select(blobs_table).where(
                blobs_table.c.session_id == str(session_id),
                blobs_table.c.filename == filename,
            )
        ).all()
    assert len(rows) == 1, (session_id, filename, len(rows))
    return rows[0]


def _author(row: object) -> str:
    return advisor_prompt_file_author(
        created_by=row.created_by,
        creation_modality=CreationModality(row.creation_modality),
        source_description=row.source_description,
    )


async def _fork(env: _Env, session_id: UUID) -> UUID:
    state = await env.service.get_current_state(session_id)
    assert state is not None
    point = await env.service.add_message(
        session_id,
        "user",
        "Continue here.",
        composition_state_id=state.id,
        writer_principal="route_user_message",
    )
    response = env.client.post(
        f"/api/sessions/{session_id}/fork",
        json={
            "operation_id": str(uuid4()),
            "from_message_id": str(point.id),
            "new_message_content": "Continue.",
        },
    )
    assert response.status_code == 201, response.text
    return UUID(response.json()["session_id"])


async def _session_with_prompt(
    env: _Env,
    *,
    filename: str,
    description: str,
    imported: bool,
) -> UUID:
    session_id = await env.session()
    source = await env.upload(session_id, "rows.csv", CSV, "text/csv")
    prompt = await _write_prompt(
        env,
        session_id,
        filename=filename,
        description=description,
        imported=imported,
    )
    response = env.import_yaml(
        session_id,
        {
            "yaml": _yaml(node_extra=INLINE_SYSTEM),
            "inline_blob_bindings": {PROMPT_SLOT: {"blob_id": str(prompt.id)}},
            "source_blob_ids": {"source": str(source.id)},
            "sink_path_bindings": SINK_BINDING,
        },
    )
    assert response.status_code == 200, response.text
    return session_id


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("description", "imported", "expected_author"),
    [
        pytest.param("uploaded", False, "user", id="user-upload"),
        pytest.param(shared_import_description("digest-1"), True, "imported", id="shared-import"),
    ],
)
async def test_copy_and_copy_of_copy_keep_original_authorship(
    tmp_path: Path,
    description: str,
    imported: bool,
    expected_author: str,
) -> None:
    env = _Env(tmp_path)
    filename = f"{expected_author}.txt"
    parent = await _session_with_prompt(
        env,
        filename=filename,
        description=description,
        imported=imported,
    )

    child = await _fork(env, parent)
    grandchild = await _fork(env, child)

    for session_id in (parent, child, grandchild):
        row = _prompt_row(env, session_id, filename)
        assert row.source_description == description
        assert _author(row) == expected_author


@pytest.mark.asyncio
async def test_original_user_and_import_records_are_the_control(tmp_path: Path) -> None:
    env = _Env(tmp_path)
    user_session = await _session_with_prompt(
        env,
        filename="user.txt",
        description="uploaded",
        imported=False,
    )
    imported_description = shared_import_description("digest-control")
    import_session = await _session_with_prompt(
        env,
        filename="imported.txt",
        description=imported_description,
        imported=True,
    )

    user = _prompt_row(env, user_session, "user.txt")
    imported = _prompt_row(env, import_session, "imported.txt")
    assert (user.source_description, _author(user)) == ("uploaded", "user")
    assert (imported.source_description, _author(imported)) == (
        imported_description,
        "imported",
    )
