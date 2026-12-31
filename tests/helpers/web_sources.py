"""Sources for Web drafts. Only use the S3 specimen for graph-only tests."""

from pathlib import Path
from typing import Any
from uuid import UUID

from sqlalchemy.engine import Engine

from elspeth.contracts.blobs import BlobRecord
from elspeth.contracts.composer_effect_receipts import UserRequest
from elspeth.contracts.session_operation import SessionOperationKind
from elspeth.web.blobs.service import BlobServiceImpl
from elspeth.web.composer.state import CompositionState
from tests.helpers.session_fences import fenced_operation_context


def graph_source(on_success: str = "rows", *, key: str = "input.csv") -> dict[str, Any]:
    """An observed CSV source for trained-operator drafts that never read rows."""
    return {
        "plugin": "aws_s3",
        "on_success": on_success,
        "options": {"bucket": "example-inputs", "key": key, "schema": {"mode": "observed"}},
        "on_validation_failure": "discard",
    }


def inline_csv_source(source: dict[str, Any], filename: str, content: str) -> dict[str, Any]:
    """Replace the graph-only source with a planner-authored CSV, keeping its wiring."""
    return {
        **source,
        "plugin": "csv",
        "options": {"schema": source["options"]["schema"]},
        "inline_blob": {"filename": filename, "mime_type": "text/csv", "content": content},
    }


def csv_source(blob_id: UUID | str, on_success: str = "rows") -> dict[str, Any]:
    """The public set_pipeline form for a session upload."""
    return {
        "plugin": "csv",
        "on_success": on_success,
        "blob_id": str(blob_id),
        "options": {"schema": {"mode": "observed"}},
        "on_validation_failure": "discard",
    }


async def upload_source(
    engine: Engine, data_dir: Path, session_id: str | UUID, content: bytes = b"value\n1\n", *, filename: str = "input.csv"
) -> BlobRecord:
    """Store the upload in the draft's session. Use its id for set_pipeline."""
    sid = UUID(str(session_id))
    media_type = "text/plain" if filename.endswith(".txt") else "text/csv"
    with fenced_operation_context(engine, sid, operation_kind=SessionOperationKind.CREATE) as context:
        return await BlobServiceImpl(engine, data_dir).create_blob(
            sid, filename, content, media_type, session_operation_context=context, origin=UserRequest()
        )


async def connect_inputs(engine: Engine, data_dir: Path, session_id: str | UUID, sources: dict[str, Any]) -> None:
    """Bind each local input in a mutable copy of a draft to its uploaded bytes."""
    for source in sources.values():
        options = source["options"]
        assert source["plugin"] in {"csv", "text"} and "blob_ref" not in options
        path = Path(options["path"])
        blob = await upload_source(engine, data_dir, session_id, path.read_bytes(), filename=path.name)
        options.update(path=blob.storage_path, blob_ref=str(blob.id))


async def connected_draft(engine: Engine, data_dir: Path, session_id: str | UUID, draft: CompositionState) -> dict[str, Any]:
    """Upload the draft's inputs before seeding its saved Web state."""
    state = draft.to_dict()
    await connect_inputs(engine, data_dir, session_id, state["sources"])
    return state
