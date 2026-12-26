"""The file review snapshot binds both bytes and blob identity."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from typing import Any, get_args
from uuid import UUID

import pytest

from elspeth.contracts.blobs import BlobCreator, BlobRecord, CreationModality
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.hashing import stable_hash
from elspeth.web.interpretation_state import approved_prompt_artifact_hash_from_options
from elspeth.web.sessions.prompt_file_review import (
    PROMPT_REVIEW_DOMAIN,
    PromptFileReviewStale,
    resolve_prompt_review_snapshot,
    verify_prompt_review_snapshot_payload,
)
from tests.unit.web.composer import test_blob_inline_tools as blob_tools

blob_env = blob_tools.blob_env


def _record_and_bytes(env: dict[str, Any], blob_id: UUID) -> tuple[Any, bytes]:
    record = env["authority"].mutate(env["operation"], lambda transaction: transaction.blobs.read_blob(blob_id=blob_id))
    return record, Path(record.storage_path).read_bytes()


def test_snapshot_records_full_text_and_distinguishes_identical_blob_bytes(blob_env: dict[str, Any]) -> None:
    first = blob_tools._create_blob(blob_env, content="Line one\n  line two\n")
    second = blob_tools._create_blob(blob_env, content="Line one\n  line two\n")
    assert first.success and second.success
    ids = [UUID(first.data["blob_id"]), UUID(second.data["blob_id"])]

    def snapshot(blob_id: UUID) -> Any:
        record, _ = _record_and_bytes(blob_env, blob_id)
        return resolve_prompt_review_snapshot(
            session_id=UUID(blob_env["session_id"]),
            node_id="classify",
            options={"prompt_template": {"blob_ref": str(blob_id), "mode": "inline_content", "sha256": record.content_hash}},
            read_blob=lambda requested: _record_and_bytes(blob_env, requested),
        )

    left = snapshot(ids[0])
    right = snapshot(ids[1])
    assert left is not None and right is not None
    assert left.bindings[0].text == "Line one\n  line two\n"
    assert left.bindings[0].content_sha256 == right.bindings[0].content_sha256
    assert left.anchor != right.anchor
    assert left.effective_artifact_hash == right.effective_artifact_hash


def test_snapshot_refuses_changed_bytes_even_when_metadata_is_unchanged(blob_env: dict[str, Any]) -> None:
    blob = blob_tools._create_blob(blob_env, content="Reviewed")
    assert blob.success
    blob_id = UUID(blob.data["blob_id"])
    record, content = _record_and_bytes(blob_env, blob_id)
    with pytest.raises(PromptFileReviewStale):
        resolve_prompt_review_snapshot(
            session_id=UUID(blob_env["session_id"]),
            node_id="classify",
            options={"prompt_template": {"blob_ref": str(blob_id), "mode": "inline_content", "sha256": record.content_hash}},
            read_blob=lambda _requested: (replace(record, size_bytes=len(content)), b"Tampered"),
        )


def test_landscape_records_admitted_prompt_identity(blob_env: dict[str, Any], tmp_path: Path) -> None:
    from sqlalchemy import select

    from elspeth.core.landscape.database import LandscapeDB
    from elspeth.core.landscape.factory import RecorderFactory
    from elspeth.core.landscape.schema import run_prompt_inputs_table
    from elspeth.web.execution.service import _run_prompt_input_evidence

    blob = blob_tools._create_blob(blob_env, content="First row\nSecond row")
    assert blob.success
    blob_id = UUID(blob.data["blob_id"])
    record, _content = _record_and_bytes(blob_env, blob_id)
    snapshot = resolve_prompt_review_snapshot(
        session_id=UUID(blob_env["session_id"]),
        node_id="classify",
        options={"prompt_template": {"blob_ref": str(blob_id), "mode": "inline_content", "sha256": record.content_hash}},
        read_blob=lambda requested: _record_and_bytes(blob_env, requested),
    )
    assert snapshot is not None
    with LandscapeDB(f"sqlite:///{tmp_path / 'landscape.db'}") as db:
        RecorderFactory(db).run_lifecycle.begin_run({}, "v1", run_id="run-1", run_prompt_inputs=_run_prompt_input_evidence((snapshot,)))
        with db.read_only_connection() as conn:
            row = conn.execute(select(run_prompt_inputs_table)).one()
        assert row.run_id == "run-1"
        assert row.blob_id == str(blob_id)
        assert row.field_path == "prompt_template"
        assert row.content_sha256 == record.content_hash
        assert row.review_anchor == snapshot.anchor


def test_run_start_uses_admitted_hash_after_blob_bytes_change(blob_env: dict[str, Any], tmp_path: Path) -> None:
    from hashlib import sha256

    from sqlalchemy import select

    from elspeth.core.landscape.database import LandscapeDB
    from elspeth.core.landscape.factory import RecorderFactory
    from elspeth.core.landscape.schema import run_prompt_inputs_table
    from elspeth.web.execution.service import _run_prompt_input_evidence

    blob = blob_tools._create_blob(blob_env, content="Reviewed")
    assert blob.success
    blob_id = UUID(blob.data["blob_id"])
    record, _content = _record_and_bytes(blob_env, blob_id)
    snapshot = resolve_prompt_review_snapshot(
        session_id=UUID(blob_env["session_id"]),
        node_id="classify",
        options={"prompt_template": {"blob_ref": str(blob_id), "mode": "inline_content", "sha256": record.content_hash}},
        read_blob=lambda requested: _record_and_bytes(blob_env, requested),
    )
    assert snapshot is not None
    Path(record.storage_path).write_bytes(b"Changed after admission")
    with LandscapeDB(f"sqlite:///{tmp_path / 'landscape.db'}") as db:
        RecorderFactory(db).run_lifecycle.begin_run(
            {}, "v1", run_id="admitted-run", run_prompt_inputs=_run_prompt_input_evidence((snapshot,))
        )
        with db.read_only_connection() as conn:
            row = conn.execute(select(run_prompt_inputs_table)).one()
    assert row.content_sha256 == record.content_hash
    assert row.content_sha256 != sha256(b"Changed after admission").hexdigest()


def test_run_prompt_inputs_update_refused(tmp_path: Path) -> None:
    from datetime import UTC, datetime

    from sqlalchemy import insert, update
    from sqlalchemy.exc import IntegrityError

    from elspeth.core.landscape.database import LandscapeDB
    from elspeth.core.landscape.schema import run_prompt_inputs_table

    with LandscapeDB(f"sqlite:///{tmp_path / 'landscape.db'}") as db:
        from elspeth.core.landscape.factory import RecorderFactory

        RecorderFactory(db).run_lifecycle.begin_run({}, "v1", run_id="run-1")
        with db.engine.begin() as conn:
            conn.execute(
                insert(run_prompt_inputs_table).values(
                    run_id="run-1",
                    node_id="classify",
                    field_path="prompt_template",
                    blob_id="b1",
                    content_sha256="a" * 64,
                    review_anchor="a" * 64,
                    admitted_at=datetime.now(UTC),
                )
            )
        with pytest.raises(IntegrityError, match="run_prompt_inputs is append-only"), db.engine.begin() as conn:
            conn.execute(update(run_prompt_inputs_table).values(content_sha256="b" * 64))


def _stored_file_review(**changed: Any) -> dict[str, Any]:
    """The row that surfacing stores for a node whose prompt is one file."""
    content = b"Rate the page."
    digest = sha256(content).hexdigest()
    record = BlobRecord(
        id=UUID(int=3),
        session_id=UUID(int=7),
        filename="prompt.txt",
        mime_type="text/plain",
        size_bytes=len(content),
        content_hash=digest,
        storage_path="unused",
        created_at=datetime(2026, 1, 1, tzinfo=UTC),
        created_by="user",
        source_description=None,
        status="ready",
        creation_modality=CreationModality.VERBATIM,
        created_from_message_id=None,
        creating_model_identifier=None,
        creating_model_version=None,
        creating_provider=None,
        creating_composer_skill_hash=None,
        creating_arguments_hash=None,
    )
    snapshot = resolve_prompt_review_snapshot(
        session_id=record.session_id,
        node_id="classify",
        options={"prompt_template": {"blob_ref": str(record.id), "mode": "inline_content", "sha256": digest}},
        read_blob=lambda _blob_id: (replace(record, **changed), content),
    )
    assert snapshot is not None
    stored: dict[str, Any] = json.loads(json.dumps(snapshot.payload()))
    return stored


def _seal(row: dict[str, Any]) -> None:
    """Give a changed row the anchor of its own content, so that only its form can refuse it."""
    bindings = [{name: value for name, value in binding.items() if name != "text"} for binding in row["bindings"]]
    row["anchor"] = stable_hash(
        {"domain": PROMPT_REVIEW_DOMAIN, "node_id": row["node_id"], "authored_surface": row["authored_surface"], "bindings": bindings}
    )


@pytest.mark.parametrize("modality", CreationModality)
@pytest.mark.parametrize("creator", get_args(BlobCreator))
@pytest.mark.parametrize("fact", [None, "recorded"])
def test_every_row_that_is_stored_today_reads_back_as_it_was_written(modality: CreationModality, creator: Any, fact: str | None) -> None:
    provenance = dict.fromkeys(_stored_file_review()["bindings"][0]["provenance"], fact)
    stored = _stored_file_review(creation_modality=modality, created_by=creator, **provenance)
    assert stored["bindings"][0]["provenance"] == provenance
    assert json.dumps(verify_prompt_review_snapshot_payload(stored).payload()) == json.dumps(stored)


@pytest.mark.parametrize(
    "damage",
    [
        pytest.param(lambda row: row.update(version=True), id="version-true"),
        pytest.param(lambda row: row.update(version=1.0), id="version-1.0"),
        pytest.param(lambda row: row.update(node_id=5), id="node-id-number"),
        pytest.param(lambda row: row.update(session_id=7), id="session-id-number"),
        pytest.param(lambda row: row.update(session_id=UUID(int=7).hex), id="session-id-other-spelling"),
        pytest.param(lambda row: row.update(note="more"), id="row-field-unknown"),
        pytest.param(lambda row: row.pop("effective_artifact_hash"), id="artifact-hash-missing"),
        pytest.param(lambda row: row["bindings"][0].update(byte_length=14.0), id="byte-length-14.0"),
        pytest.param(lambda row: row["bindings"][0].update(filename=None), id="filename-null"),
        pytest.param(lambda row: row["bindings"][0].update(blob_id=3), id="blob-id-number"),
        pytest.param(lambda row: row["bindings"][0].update(created_by=None), id="creator-null"),
        pytest.param(lambda row: row["bindings"][0].update(creation_modality=1), id="modality-number"),
        pytest.param(lambda row: row["bindings"][0].update(note="more"), id="binding-field-unknown"),
        pytest.param(lambda row: row["bindings"][0].update(text=None), id="text-null"),
        pytest.param(lambda row: row["bindings"][0].update(text=5), id="text-number"),
        pytest.param(lambda row: row["bindings"][0].update(provenance=None), id="provenance-null"),
        pytest.param(lambda row: row["bindings"][0].update(provenance=[]), id="provenance-list"),
        pytest.param(lambda row: row["bindings"][0]["provenance"].pop("creating_provider"), id="provenance-fact-missing"),
        pytest.param(lambda row: row["bindings"][0]["provenance"].update(creating_provider=1), id="provenance-fact-number"),
        pytest.param(lambda row: row["bindings"][0]["provenance"].update(note=None), id="provenance-fact-unknown"),
    ],
)
def test_a_damaged_stored_review_is_refused_and_not_filled_in(damage: Callable[[dict[str, Any]], object]) -> None:
    stored = _stored_file_review()
    verify_prompt_review_snapshot_payload(stored)
    damage(stored)
    _seal(stored)
    with pytest.raises(AuditIntegrityError):
        verify_prompt_review_snapshot_payload(stored)


def test_a_one_byte_file_whose_stored_length_is_true_is_refused() -> None:
    stored = _stored_file_review()
    text = "x"
    digest = sha256(text.encode()).hexdigest()
    stored["authored_surface"]["prompt_template"]["sha256"] = digest
    stored["bindings"][0].update(text=text, content_sha256=digest, byte_length=1)
    stored["effective_artifact_hash"] = approved_prompt_artifact_hash_from_options({"prompt_template": text})
    _seal(stored)
    verify_prompt_review_snapshot_payload(stored)
    stored["bindings"][0]["byte_length"] = True
    _seal(stored)
    with pytest.raises(AuditIntegrityError):
        verify_prompt_review_snapshot_payload(stored)
