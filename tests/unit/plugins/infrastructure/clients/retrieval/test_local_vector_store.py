"""The sqlite-vec store adapter against a real store file in tmp_path (needs the sqlite-vec extra)."""

from __future__ import annotations

import json
import multiprocessing
import sqlite3
import struct
from multiprocessing.queues import Queue
from multiprocessing.synchronize import Event
from pathlib import Path
from typing import cast

import pytest
from pydantic import ValidationError

from elspeth.plugins.infrastructure.clients.embedding import HashingEmbedder, HashingEmbeddingConfig
from elspeth.plugins.infrastructure.clients.retrieval import local_vector_store as store_module
from elspeth.plugins.infrastructure.clients.retrieval.local_vector import (
    LocalVectorConnection,
    LocalVectorStoreError,
    StoredPoint,
    vectors_match,
)
from elspeth.plugins.infrastructure.clients.retrieval.local_vector_store import (
    STORE_FILE_NAME,
    check_local_vector_runtime,
    open_local_vector_store,
)

sqlite_vec = pytest.importorskip("sqlite_vec")

_DIMENSIONS = 128
_EMBEDDER = HashingEmbedder(HashingEmbeddingConfig(provider="hashing", dimensions=_DIMENSIONS))


def _connection(path: Path, collection: str = "approved_documents") -> LocalVectorConnection:
    return LocalVectorConnection.model_validate({"collection": collection, "persist_directory": str(path)})


def _point(doc_id: str, text: str, **metadata: str | int | float | bool | None) -> StoredPoint:
    vector = _EMBEDDER.embed(text)
    assert vector is not None
    return StoredPoint(doc_id=doc_id, document=text, embedding=_EMBEDDER.fingerprint, vector=vector, metadata=metadata)


def _created(folder: Path) -> None:
    store = open_local_vector_store(_connection(folder), create=True)
    try:
        store.create(_EMBEDDER.identity)
    finally:
        store.close()


def test_create_upsert_query_and_retrieve_round_trip(tmp_path: Path) -> None:
    store = open_local_vector_store(_connection(tmp_path / "store"), create=True)
    try:
        assert store.inspect(_EMBEDDER.fingerprint) is None
        store.create(_EMBEDDER.identity)
        store.upsert(_point("refunds", "Refunds are paid within ten working days.", title="Refunds", rank=1, urgent=True))
        store.upsert(_point("passwords", "Passwords rotate every quarter."))
        state = store.inspect(_EMBEDDER.fingerprint)
        assert state is not None
        assert (state.dimensions, state.cosine, state.point_count, state.foreign_count) == (_DIMENSIONS, True, 2, 0)
        query = _EMBEDDER.embed("when are refunds paid")
        assert query is not None
        hits, skipped = store.query(query, 5)
        assert skipped == []
        assert [hit.doc_id for hit in hits] == ["refunds", "passwords"]
        # bool and int survive the round trip as distinct types.
        assert dict(hits[0].metadata) == {"title": "Refunds", "rank": 1, "urgent": True}
        assert type(hits[0].metadata["urgent"]) is bool
        assert hits[0].similarity > hits[1].similarity
        found = store.retrieve("refunds")
        assert found is not None
        assert (found.doc_id, found.document, found.embedding) == (
            "refunds",
            "Refunds are paid within ten working days.",
            _EMBEDDER.fingerprint,
        )
        assert vectors_match(found.vector, _point("refunds", "Refunds are paid within ten working days.").vector)
        assert store.retrieve("absent") is None
        store.upsert(_point("refunds", "Refunds now take five working days."))
        replaced = store.retrieve("refunds")
        assert replaced is not None and replaced.document == "Refunds now take five working days."
        after = store.inspect(_EMBEDDER.fingerprint)
        assert after is not None and after.point_count == 2
    finally:
        store.close()


def test_the_similarity_is_cosine(tmp_path: Path) -> None:
    store = open_local_vector_store(_connection(tmp_path / "store"), create=True)
    try:
        store.create(_EMBEDDER.identity)
        point = _point("refunds", "refunds paid")
        store.upsert(point)
        (hit,), _skipped = store.query(point.vector, 1)
        assert hit.similarity == pytest.approx(1.0, abs=1e-6)
    finally:
        store.close()


def test_create_is_a_no_op_when_the_collection_exists(tmp_path: Path) -> None:
    folder = tmp_path / "store"
    _created(folder)
    store = open_local_vector_store(_connection(folder), create=True)
    try:
        other = HashingEmbedder(HashingEmbeddingConfig(provider="hashing", dimensions=_DIMENSIONS * 2))
        store.create(other.identity)
        state = store.inspect(_EMBEDDER.fingerprint)
        assert state is not None and state.dimensions == _DIMENSIONS
        # The first creator's identity stands.
        assert (state.embedding, state.embedding_description) == (_EMBEDDER.fingerprint, f"hashing, {_DIMENSIONS} dimensions")
    finally:
        store.close()


def test_points_persist_across_reopen_and_foreign_points_are_counted(tmp_path: Path) -> None:
    folder = tmp_path / "store"
    store = open_local_vector_store(_connection(folder), create=True)
    store.create(_EMBEDDER.identity)
    store.upsert(_point("refunds", "Refunds are paid within ten working days."))
    store.close()
    other = HashingEmbedder(HashingEmbeddingConfig(provider="hashing", dimensions=_DIMENSIONS * 2))
    reopened = open_local_vector_store(_connection(folder), create=False)
    try:
        state = reopened.inspect(other.fingerprint)
        assert state is not None
        assert (state.point_count, state.foreign_count) == (1, 1)
    finally:
        reopened.close()


def test_a_search_open_never_creates_the_store(tmp_path: Path) -> None:
    folder = tmp_path / "store"
    with pytest.raises(LocalVectorStoreError, match="no store file"):
        open_local_vector_store(_connection(folder), create=False)
    assert not folder.exists()


def test_two_handles_on_one_file_coexist(tmp_path: Path) -> None:
    folder = tmp_path / "store"
    _created(folder)
    writer = open_local_vector_store(_connection(folder), create=True)
    reader = open_local_vector_store(_connection(folder), create=False)
    try:
        writer.upsert(_point("refunds", "refunds paid"))
        assert reader.retrieve("refunds") is not None
    finally:
        writer.close()
        reader.close()


def _write_points(folder: str, prefix: str, count: int, start: Event, errors: Queue[str]) -> None:
    try:
        store = open_local_vector_store(_connection(Path(folder)), create=True)
        start.wait()
        try:
            for index in range(count):
                store.upsert(_point(f"{prefix}-{index}", f"document {prefix} number {index} about refunds"))
        finally:
            store.close()
    except BaseException as exc:
        errors.put(f"{prefix}: {type(exc).__name__}: {exc}")


def _read_points(folder: str, start: Event, done: Event, errors: Queue[str]) -> None:
    try:
        store = open_local_vector_store(_connection(Path(folder)), create=False)
        start.wait()
        query = _EMBEDDER.embed("refunds")
        assert query is not None
        last = 0
        try:
            while not done.is_set():
                state = store.inspect(_EMBEDDER.fingerprint)
                assert state is not None
                if state.point_count < last:
                    errors.put(f"reader: point count went from {last} to {state.point_count}")
                last = state.point_count
                store.query(query, 5)
        finally:
            store.close()
    except BaseException as exc:
        errors.put(f"reader: {type(exc).__name__}: {exc}")


def test_two_writer_processes_and_a_reader_share_one_file_without_lock_errors(tmp_path: Path) -> None:
    folder = tmp_path / "store"
    _created(folder)
    context = multiprocessing.get_context("spawn")
    start, done, errors = context.Event(), context.Event(), context.Queue()
    per_writer = 40
    writers = [context.Process(target=_write_points, args=(str(folder), prefix, per_writer, start, errors)) for prefix in ("a", "b")]
    reader = context.Process(target=_read_points, args=(str(folder), start, done, errors))
    for process in (*writers, reader):
        process.start()
    start.set()
    for process in writers:
        process.join(120)
    done.set()
    reader.join(120)
    reported = []
    while not errors.empty():
        reported.append(errors.get())
    assert reported == []
    assert [process.exitcode for process in (*writers, reader)] == [0, 0, 0]
    store = open_local_vector_store(_connection(folder), create=False)
    try:
        state = store.inspect(_EMBEDDER.fingerprint)
        assert state is not None and state.point_count == 2 * per_writer
        assert all(store.retrieve(f"{prefix}-{index}") is not None for prefix in ("a", "b") for index in range(per_writer))
    finally:
        store.close()


def test_rows_written_by_another_tool_are_parsed_at_the_boundary(tmp_path: Path) -> None:
    folder = tmp_path / "store"
    _created(folder)
    good = _point("refunds", "refunds paid")
    blob = struct.pack(f"<{_DIMENSIONS}f", *good.vector)
    db = sqlite3.connect(folder / STORE_FILE_NAME)
    rows = [
        ("refunds", "refunds paid", good.embedding, "{}", blob),
        ("odd-metadata", "refunds paid", good.embedding, json.dumps({"nested": {"x": 1}}), blob),
        ("odd-json", "refunds paid", good.embedding, "not json", blob),
        ("short-vector", "refunds paid", good.embedding, "{}", blob[:-4]),
    ]
    db.executemany(
        "INSERT INTO elspeth_vector_points (collection, doc_id, document, embedding, metadata, vector) VALUES ('approved_documents', ?, ?, ?, ?, ?)",
        rows,
    )
    db.commit()
    db.close()
    store = open_local_vector_store(_connection(folder), create=False)
    try:
        hits, skipped = store.query(good.vector, 10)
        assert [hit.doc_id for hit in hits] == ["refunds"]
        assert sorted(item["id"] for item in skipped) == ["odd-json", "odd-metadata"]
        assert {item["reason"] for item in skipped} == {"malformed_point"}
        state = store.inspect(_EMBEDDER.fingerprint)
        # The wrong-length vector cannot be searched: it counts as foreign.
        assert state is not None and (state.point_count, state.foreign_count) == (4, 1)
        with pytest.raises(LocalVectorStoreError, match="malformed"):
            store.retrieve("short-vector")
        with pytest.raises(LocalVectorStoreError, match="malformed"):
            store.retrieve("odd-json")
    finally:
        store.close()


def test_a_collection_with_another_distance_reports_it(tmp_path: Path) -> None:
    folder = tmp_path / "store"
    _created(folder)
    db = sqlite3.connect(folder / STORE_FILE_NAME)
    db.execute("UPDATE elspeth_vector_collections SET distance = 'l2'")
    db.commit()
    db.close()
    store = open_local_vector_store(_connection(folder), create=False)
    try:
        state = store.inspect(_EMBEDDER.fingerprint)
        assert state is not None and state.cosine is False
    finally:
        store.close()


def test_a_file_of_another_layout_is_refused(tmp_path: Path) -> None:
    folder = tmp_path / "store"
    _created(folder)
    db = sqlite3.connect(folder / STORE_FILE_NAME)
    db.execute("PRAGMA user_version = 99")
    db.commit()
    db.close()
    store = open_local_vector_store(_connection(folder), create=False)
    try:
        with pytest.raises(LocalVectorStoreError, match="not written by this version"):
            store.inspect(_EMBEDDER.fingerprint)
    finally:
        store.close()


def test_the_extension_is_loaded_from_the_installed_package_only() -> None:
    package = Path(sqlite_vec.__file__).resolve().parent
    assert Path(store_module._extension_path()).parent == package
    # The connection options carry no extension path a pipeline could set.
    with pytest.raises(ValidationError):
        LocalVectorConnection.model_validate({"collection": "c-1", "persist_directory": "x", "extension_path": "/elsewhere/vec0"})
    check_local_vector_runtime()


class _NoExtensionConnection:
    """An sqlite3 connection of an interpreter built without extension loading: it has no enable_load_extension."""

    def close(self) -> None:
        pass


def test_an_interpreter_that_cannot_load_extensions_is_refused_clearly() -> None:
    with pytest.raises(LocalVectorStoreError, match="cannot load extensions") as raised:
        store_module._load_extension(cast(sqlite3.Connection, _NoExtensionConnection()), store_module._extension_path())
    assert raised.value.retryable is False
