"""The local vector store adapter: one SQLite file with the sqlite-vec extension.

This is the only module that imports ``sqlite_vec`` (the optional
``sqlite-vec`` extra). It is imported lazily, when a store is opened, so plugin
discovery and the catalog stay complete without the extra.

The store is ``<persist_directory>/vectors.sqlite3``: ordinary STRICT tables
(one row per collection, recording the embedding identity that builds it, and
one row per document) with vectors kept as
little-endian float32 blobs, ranked by sqlite-vec's ``vec_distance_cosine``.
SQLite in WAL mode lets several processes open one file: readers never block,
and writers take the database lock in turn (``BEGIN IMMEDIATE`` with a busy
timeout), so multi-worker runs can share a store.

The extension is loaded only from the installed ``sqlite_vec`` package's own
folder, never from a configured path, and extension loading is switched off
again straight after.

What the file holds is parsed here at the boundary into the owned types of
``local_vector``; any failure becomes ``LocalVectorStoreError``.
"""

from __future__ import annotations

import json
import math
import sqlite3
import struct
import threading
from pathlib import Path
from typing import Any
from urllib.parse import quote

from elspeth.plugins.infrastructure.clients.embedding import EmbeddingIdentity
from elspeth.plugins.infrastructure.clients.retrieval.local_vector import (
    CollectionState,
    LocalVectorConnection,
    LocalVectorStore,
    LocalVectorStoreError,
    ScalarValue,
    SkippedHit,
    StoredHit,
    StoredPoint,
)

LOCAL_VECTOR_STORE_KIND = "sqlite-vec"
STORE_FILE_NAME = "vectors.sqlite3"
INSTALL_HINT = "the local vector store needs the optional 'sqlite-vec' extra (install elspeth[sqlite-vec])"

# Bumped when the table layout changes; a file written under another layout is refused.
_SCHEMA_VERSION = 1
_BUSY_TIMEOUT_SECONDS = 30.0
_COLLECTIONS = "elspeth_vector_collections"
_POINTS = "elspeth_vector_points"
_SCHEMA = (
    f"CREATE TABLE IF NOT EXISTS {_COLLECTIONS} ("
    "name TEXT PRIMARY KEY, dimensions INTEGER NOT NULL, distance TEXT NOT NULL, "
    "embedding TEXT NOT NULL, embedding_description TEXT NOT NULL) STRICT",
    f"CREATE TABLE IF NOT EXISTS {_POINTS} ("
    "collection TEXT NOT NULL, doc_id TEXT NOT NULL, document TEXT NOT NULL, embedding TEXT NOT NULL, "
    "metadata TEXT NOT NULL, vector BLOB NOT NULL, PRIMARY KEY (collection, doc_id)) STRICT",
)
_SCALAR_TYPES: frozenset[type] = frozenset({str, int, float, bool})
# sqlite3 failures that a later attempt can clear (a lock held past the busy timeout, a full disk).
_TRANSIENT = (sqlite3.OperationalError,)


def _store_error(action: str, exc: BaseException) -> LocalVectorStoreError:
    return LocalVectorStoreError(f"{action} failed ({type(exc).__name__}: {exc})", retryable=isinstance(exc, _TRANSIENT))


def _extension_path() -> str:
    """The sqlite-vec loadable library inside the installed package (SQLite adds the platform suffix)."""
    try:
        import sqlite_vec
    except ImportError as exc:
        raise LocalVectorStoreError(INSTALL_HINT, retryable=False) from exc
    return str(Path(sqlite_vec.__file__).resolve().parent / "vec0")


def _load_extension(connection: sqlite3.Connection, extension: str) -> None:
    try:
        enable = connection.enable_load_extension
    except AttributeError as exc:
        raise LocalVectorStoreError(
            "this Python's sqlite3 module cannot load extensions; the local vector store needs one that can", retryable=False
        ) from exc
    try:
        enable(True)
        try:
            connection.load_extension(extension)
        finally:
            enable(False)
    except sqlite3.Error as exc:
        raise LocalVectorStoreError(f"cannot load the sqlite-vec extension ({type(exc).__name__}: {exc})", retryable=False) from exc


def check_local_vector_runtime() -> None:
    """Refuse early when the extra is missing or this interpreter cannot load the extension. Touches no store."""
    extension = _extension_path()
    connection = sqlite3.connect(":memory:")
    try:
        _load_extension(connection, extension)
    finally:
        connection.close()


def open_local_vector_store(connection: LocalVectorConnection, *, create: bool) -> LocalVectorStore:
    """Open the store file; ``create`` makes the folder and file when absent (the index sink), else they must exist."""
    extension = _extension_path()
    folder = Path(connection.persist_directory)
    path = folder / STORE_FILE_NAME
    if create:
        try:
            folder.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise LocalVectorStoreError(f"cannot create the store folder ({type(exc).__name__})", retryable=False) from exc
    elif not path.is_file():
        raise LocalVectorStoreError("there is no store file in the configured folder", retryable=False)
    uri = f"file:{quote(str(path.resolve()))}?mode={'rwc' if create else 'rw'}"
    try:
        db = sqlite3.connect(uri, uri=True, timeout=_BUSY_TIMEOUT_SECONDS, isolation_level=None, check_same_thread=False)
    except sqlite3.Error as exc:
        raise LocalVectorStoreError(f"cannot open the store file ({type(exc).__name__}: {exc})", retryable=False) from exc
    try:
        _load_extension(db, extension)
        if create:
            db.execute("PRAGMA journal_mode=WAL")
    except LocalVectorStoreError:
        db.close()
        raise
    except sqlite3.Error as exc:
        db.close()
        raise _store_error("store setup", exc) from exc
    return SqliteVecStore(db, connection.collection)


def _vector_blob(vector: tuple[float, ...]) -> bytes:
    return struct.pack(f"<{len(vector)}f", *vector)


def _parse_vector(raw: object) -> tuple[float, ...] | None:
    if type(raw) is not bytes or not raw or len(raw) % 4:
        return None
    values: tuple[float, ...] = struct.unpack(f"<{len(raw) // 4}f", raw)
    if not all(math.isfinite(value) for value in values):
        return None
    return values


def _parse_metadata(raw: object) -> dict[str, ScalarValue] | None:
    if type(raw) is not str:
        return None
    try:
        decoded: Any = json.loads(raw, parse_constant=_reject_constant)
    except ValueError:
        return None
    if type(decoded) is not dict:
        return None
    metadata: dict[str, ScalarValue] = {}
    for name, value in decoded.items():
        if value is not None and type(value) not in _SCALAR_TYPES:
            return None
        metadata[name] = value
    return metadata


def _reject_constant(name: str) -> object:
    raise ValueError(f"non-finite number {name}")


def _parse_point_row(row: object) -> tuple[str, str, str, dict[str, ScalarValue]] | None:
    """(doc_id, document, embedding fingerprint, metadata) from the first four columns, or None when malformed."""
    if type(row) is not tuple or len(row) < 4:
        return None
    doc_id, document, embedding = row[0], row[1], row[2]
    if type(doc_id) is not str or not doc_id or type(document) is not str or not document or type(embedding) is not str:
        return None
    metadata = _parse_metadata(row[3])
    if metadata is None:
        return None
    return doc_id, document, embedding, metadata


class SqliteVecStore(LocalVectorStore):
    """One collection of one store file."""

    def __init__(self, db: sqlite3.Connection, collection: str) -> None:
        self._db = db
        self._collection = collection
        # One connection per store object; the engine may call it from several threads.
        self._lock = threading.Lock()

    def _check_schema(self) -> bool:
        """True when the file holds our tables; refuses a file written under another layout."""
        version = self._db.execute("PRAGMA user_version").fetchone()[0]
        tables = {row[0] for row in self._db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        ours = {_COLLECTIONS, _POINTS} & tables
        if not ours and version == 0:
            return False
        if ours != {_COLLECTIONS, _POINTS} or version != _SCHEMA_VERSION:
            raise LocalVectorStoreError("the store file was not written by this version of the local vector store", retryable=False)
        return True

    def inspect(self, fingerprint: str) -> CollectionState | None:
        with self._lock:
            try:
                if not self._check_schema():
                    return None
                row = self._db.execute(
                    f"SELECT dimensions, distance, embedding, embedding_description FROM {_COLLECTIONS} WHERE name = ?",
                    (self._collection,),
                ).fetchone()
                if row is None:
                    return None
                dimensions, distance, embedding, description = row
                if (
                    type(dimensions) is not int
                    or dimensions <= 0
                    or type(distance) is not str
                    or type(embedding) is not str
                    or type(description) is not str
                ):
                    raise LocalVectorStoreError("the store holds a malformed collection record", retryable=False)
                point_count, foreign_count = self._db.execute(
                    f"SELECT COUNT(*), COALESCE(SUM(embedding != ? OR length(vector) != ?), 0) FROM {_POINTS} WHERE collection = ?",
                    (fingerprint, dimensions * 4, self._collection),
                ).fetchone()
            except sqlite3.Error as exc:
                raise _store_error("collection inspection", exc) from exc
        return CollectionState(
            dimensions=dimensions,
            cosine=distance == "cosine",
            embedding=embedding,
            embedding_description=description,
            point_count=point_count,
            foreign_count=foreign_count,
        )

    def create(self, identity: EmbeddingIdentity) -> None:
        """Create the collection unless another process already has; the caller re-inspects either way."""
        with self._lock:
            try:
                self._db.execute("BEGIN IMMEDIATE")
                try:
                    for statement in _SCHEMA:
                        self._db.execute(statement)
                    self._db.execute(f"PRAGMA user_version = {_SCHEMA_VERSION}")
                    self._db.execute(
                        f"INSERT INTO {_COLLECTIONS} (name, dimensions, distance, embedding, embedding_description) "
                        "VALUES (?, ?, 'cosine', ?, ?) ON CONFLICT (name) DO NOTHING",
                        (self._collection, identity.dimensions, identity.fingerprint, identity.description),
                    )
                except BaseException:
                    self._db.execute("ROLLBACK")
                    raise
                self._db.execute("COMMIT")
            except sqlite3.Error as exc:
                raise _store_error("collection creation", exc) from exc

    def query(self, vector: tuple[float, ...], limit: int) -> tuple[list[StoredHit], list[SkippedHit]]:
        with self._lock:
            try:
                rows = self._db.execute(
                    f"SELECT doc_id, document, embedding, metadata, vec_distance_cosine(vector, ?) AS distance FROM {_POINTS} "
                    "WHERE collection = ? AND length(vector) = ? ORDER BY distance LIMIT ?",
                    (_vector_blob(vector), self._collection, len(vector) * 4, limit),
                ).fetchall()
            except sqlite3.Error as exc:
                raise _store_error("search", exc) from exc
        hits: list[StoredHit] = []
        skipped: list[SkippedHit] = []
        for row in rows:
            parsed = _parse_point_row(row)
            distance = row[4]
            if parsed is None or type(distance) is not float or not math.isfinite(distance):
                skipped.append({"reason": "malformed_point", "id": row[0] if type(row[0]) is str else None})
                continue
            doc_id, document, embedding, metadata = parsed
            hits.append(StoredHit(doc_id=doc_id, document=document, embedding=embedding, similarity=1.0 - distance, metadata=metadata))
        return hits, skipped

    def upsert(self, point: StoredPoint) -> None:
        metadata = json.dumps(dict(point.metadata), sort_keys=True, allow_nan=False)
        with self._lock:
            try:
                self._db.execute("BEGIN IMMEDIATE")
                try:
                    self._db.execute(
                        f"INSERT INTO {_POINTS} (collection, doc_id, document, embedding, metadata, vector) VALUES (?, ?, ?, ?, ?, ?) "
                        "ON CONFLICT (collection, doc_id) DO UPDATE SET document = excluded.document, embedding = excluded.embedding, "
                        "metadata = excluded.metadata, vector = excluded.vector",
                        (self._collection, point.doc_id, point.document, point.embedding, metadata, _vector_blob(point.vector)),
                    )
                except BaseException:
                    self._db.execute("ROLLBACK")
                    raise
                self._db.execute("COMMIT")
            except sqlite3.Error as exc:
                raise _store_error("upsert", exc) from exc

    def retrieve(self, doc_id: str) -> StoredPoint | None:
        with self._lock:
            try:
                row = self._db.execute(
                    f"SELECT doc_id, document, embedding, metadata, vector FROM {_POINTS} WHERE collection = ? AND doc_id = ?",
                    (self._collection, doc_id),
                ).fetchone()
            except sqlite3.Error as exc:
                raise _store_error("read-back", exc) from exc
        if row is None:
            return None
        parsed = _parse_point_row(row)
        vector = _parse_vector(row[4])
        if parsed is None or vector is None:
            raise LocalVectorStoreError("the stored point is malformed", retryable=False)
        stored_id, document, embedding, metadata = parsed
        return StoredPoint(doc_id=stored_id, document=document, embedding=embedding, vector=vector, metadata=metadata)

    def close(self) -> None:
        with self._lock:
            self._db.close()
