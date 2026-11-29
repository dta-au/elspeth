"""End-to-end smoke test: depends_on index pipeline -> embedded store -> retrieval (needs the sqlite-vec extra).

1. The query pipeline declares depends_on for the indexing pipeline.
2. The indexing pipeline writes 10 documents through the sqlite_vec_index sink.
3. The search transform's audited readiness check passes.
4. Each of 5 questions retrieves its document.
5. The audit trail holds a commit and a read-back per document, the readiness
   call, and one VECTOR call per search.
6. A query run with another embedding is refused at runtime preflight.

Everything is written under tmp_path, never into examples/.
"""

from __future__ import annotations

import json
import shutil
import sqlite3
from pathlib import Path

import pytest

from elspeth.contracts.errors import RuntimePreflightFailedError

pytest.importorskip("sqlite_vec")

_EXPECTED_TOP_DOCUMENT = {
    1: "doc-diabetes-overview",
    2: "doc-photosynthesis",
    3: "doc-earthquakes",
    4: "doc-mitochondria",
    5: "doc-vaccines",
}


def _index_yaml(root: Path, store: Path, audit_db: Path) -> str:
    return f"""\
sources:
  primary:
    plugin: csv
    on_success: output
    options:
      path: {root / "documents.csv"}
      schema:
        mode: fixed
        fields:
        - 'doc_id: str'
        - 'text_content: str'
        - 'topic: str'
        - 'subtopic: str'
      on_validation_failure: discard

sinks:
  output:
    plugin: sqlite_vec_index
    on_write_failure: discard
    options:
      collection: smoke-test-facts
      persist_directory: {store}
      embedding: {{provider: hashing, dimensions: 512}}
      field_mapping:
        id_field: doc_id
        content_field: text_content
        metadata_fields: [topic, subtopic]
      schema:
        mode: fixed
        fields:
        - 'doc_id: str'
        - 'text_content: str'
        - 'topic: str'
        - 'subtopic: str'

landscape:
  url: sqlite:///{audit_db}
payload_store:
  backend: filesystem
  base_path: {root / "payloads"}
"""


def _query_yaml(root: Path, store: Path, audit_db: Path) -> str:
    return f"""\
depends_on:
- name: index_corpus
  settings: ./index_pipeline.yaml

sources:
  primary:
    plugin: csv
    on_success: rag_in
    options:
      path: {root / "questions.csv"}
      schema:
        mode: fixed
        fields:
        - 'id: int'
        - 'question: str'
      on_validation_failure: discard

transforms:
- name: retrieve
  plugin: sqlite_vec_search
  input: rag_in
  on_success: output
  on_error: quarantine
  options:
    query_field: question
    output_prefix: sci
    collection: smoke-test-facts
    persist_directory: {store}
    embedding: {{provider: hashing, dimensions: 512}}
    top_k: 3
    min_score: 0.05
    on_no_results: quarantine
    schema:
      mode: flexible
      fields:
      - 'id: int'
      - 'question: str'

sinks:
  output:
    plugin: json
    on_write_failure: discard
    options:
      path: {root / "output" / "results.jsonl"}
      schema: {{mode: observed}}
      format: jsonl
  quarantine:
    plugin: json
    on_write_failure: discard
    options:
      path: {root / "output" / "quarantined.jsonl"}
      schema: {{mode: observed}}
      format: jsonl

landscape:
  url: sqlite:///{audit_db}
payload_store:
  backend: filesystem
  base_path: {root / "payloads"}
"""


@pytest.fixture
def example_dir(tmp_path: Path) -> Path:
    source = Path("examples/sqlite_vec_rag_indexed")
    root = tmp_path / "sqlite_vec_rag_indexed"
    root.mkdir()
    shutil.copy(source / "documents.csv", root / "documents.csv")
    shutil.copy(source / "questions.csv", root / "questions.csv")
    (root / "output").mkdir()
    (root / "runs").mkdir()
    store = root / "vector_store"
    audit_db = root / "runs" / "audit.db"
    (root / "index_pipeline.yaml").write_text(_index_yaml(root, store, audit_db))
    (root / "query_pipeline.yaml").write_text(_query_yaml(root, store, audit_db))
    return root


def test_index_then_query_retrieves_each_questions_document(example_dir: Path) -> None:
    from elspeth.cli import bootstrap_and_run

    result = bootstrap_and_run(example_dir / "query_pipeline.yaml")
    assert result.status.name == "COMPLETED"

    lines = (example_dir / "output" / "results.jsonl").read_text().strip().split("\n")
    rows = [json.loads(line) for line in lines]
    assert len(rows) == 5
    top = {row["id"]: json.loads(row["sci__rag_sources"])["sources"][0]["source_id"] for row in rows}
    assert top == _EXPECTED_TOP_DOCUMENT
    assert (
        not (example_dir / "output" / "quarantined.jsonl").exists()
        or not (example_dir / "output" / "quarantined.jsonl").read_text().strip()
    )

    connection = sqlite3.connect(str(example_dir / "runs" / "audit.db"))
    try:
        runs = connection.execute("SELECT status, COUNT(*) FROM runs GROUP BY status").fetchall()
        effect_attempts = connection.execute(
            "SELECT action, member_ordinal IS NULL, state, COUNT(*) FROM sink_effect_attempts"
            " WHERE call_kind = 'vector' GROUP BY 1, 2, 3 ORDER BY 1"
        ).fetchall()
        search_calls = connection.execute(
            "SELECT c.status, COUNT(*) FROM calls c JOIN node_states s ON s.state_id = c.state_id WHERE c.call_type = 'vector' GROUP BY 1"
        ).fetchall()
        readiness_calls = connection.execute(
            "SELECT c.status, COUNT(*) FROM calls c JOIN operations o ON o.operation_id = c.operation_id"
            " WHERE c.call_type = 'vector' AND o.operation_type = 'runtime_preflight' GROUP BY 1"
        ).fetchall()
    finally:
        connection.close()
    assert runs == [("completed", 2)]
    # Index run: one group inspection, then a commit and a read-back reconcile per document.
    assert effect_attempts == [("commit", 0, "returned", 10), ("inspect", 1, "returned", 1), ("reconcile", 0, "returned", 10)]
    # Query run: one audited readiness check, then one search per question.
    assert readiness_calls == [("success", 1)]
    assert search_calls == [("success", 5)]


def test_a_query_run_with_another_embedding_is_refused_before_any_row(example_dir: Path) -> None:
    from elspeth.cli import bootstrap_and_run

    assert bootstrap_and_run(example_dir / "query_pipeline.yaml").status.name == "COMPLETED"
    query = example_dir / "query_pipeline.yaml"
    query.write_text(
        query.read_text()
        .replace("depends_on:\n- name: index_corpus\n  settings: ./index_pipeline.yaml\n", "")
        .replace("    embedding: {provider: hashing, dimensions: 512}", "    embedding: {provider: hashing, dimensions: 256}")
    )
    (example_dir / "output" / "results.jsonl").unlink()
    with pytest.raises(RuntimePreflightFailedError, match="holds 512-dimension vectors; the embedding produces 256"):
        bootstrap_and_run(query)
    assert not (example_dir / "output" / "results.jsonl").exists()


# --- Semantic route: embedding transform -> row vectors -> sqlite_vec_index -> HTTP query embedding ---

_EMBED_ENDPOINT = "https://embeddings.example.test/v1"
_EMBEDDING_BLOCK = (
    f"{{provider: openai_compatible, endpoint: {_EMBED_ENDPOINT}, model: smoke-model, dimensions: 512, api_key: '${{EMBEDDING_API_KEY}}'}}"
)


def _fake_embeddings(request: object) -> object:
    """A stand-in service: the hashing embedder's vector, so rankings are known; the plumbing is what is tested."""
    import httpx

    from elspeth.plugins.infrastructure.clients.embedding import HashingEmbedder, HashingEmbeddingConfig

    assert isinstance(request, httpx.Request)
    text = json.loads(request.content)["input"][0]
    vector = HashingEmbedder(HashingEmbeddingConfig(provider="hashing", dimensions=512)).embed(text)
    assert vector is not None
    return httpx.Response(200, json={"data": [{"index": 0, "embedding": list(vector)}], "model": "smoke-model"})


def _semantic(example_dir: Path) -> None:
    index = example_dir / "index_pipeline.yaml"
    text = index.read_text()
    text = text.replace(
        "    on_success: output\n    options:\n      path:",
        "    on_success: to_embed\n    options:\n      path:",
    ).replace(
        "\nsinks:\n",
        "\ntransforms:\n"
        "- name: embed\n  plugin: embedding\n  input: to_embed\n  on_success: output\n  on_error: discard\n  options:\n"
        "    text_field: text_content\n    output_field: text_vector\n"
        f"    embedding: {_EMBEDDING_BLOCK}\n"
        "    schema: {mode: observed}\n"
        "\nsinks:\n",
    )
    text = text.replace(
        "      embedding: {provider: hashing, dimensions: 512}\n      field_mapping:\n        id_field: doc_id\n        content_field: text_content\n",
        "      embedding: {provider: openai_compatible, model: smoke-model, dimensions: 512}\n      field_mapping:\n"
        "        id_field: doc_id\n        content_field: text_content\n        vector_field: text_vector\n",
    ).replace(
        "      schema:\n        mode: fixed\n        fields:\n        - 'doc_id: str'\n        - 'text_content: str'\n        - 'topic: str'\n        - 'subtopic: str'\n\nlandscape:",
        "      schema: {mode: observed}\n\nlandscape:",
    )
    index.write_text(text)
    query = example_dir / "query_pipeline.yaml"
    query.write_text(query.read_text().replace("    embedding: {provider: hashing, dimensions: 512}", f"    embedding: {_EMBEDDING_BLOCK}"))


def test_semantic_index_then_query_records_every_embedding_call(example_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import respx

    from elspeth.cli import bootstrap_and_run

    monkeypatch.setenv("EMBEDDING_API_KEY", "test-embedding-bearer-value")
    monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "test-fingerprint-material")  # secret-scan: allow-this-line
    _semantic(example_dir)
    with respx.mock(assert_all_mocked=True) as router:
        route = router.post(f"{_EMBED_ENDPOINT}/embeddings").mock(side_effect=_fake_embeddings)
        result = bootstrap_and_run(example_dir / "query_pipeline.yaml")
    assert result.status.name == "COMPLETED"
    # Ten documents embedded by the transform, five questions by the search.
    assert route.call_count == 15

    rows = [json.loads(line) for line in (example_dir / "output" / "results.jsonl").read_text().strip().split("\n")]
    top = {row["id"]: json.loads(row["sci__rag_sources"])["sources"][0]["source_id"] for row in rows}
    assert top == _EXPECTED_TOP_DOCUMENT

    connection = sqlite3.connect(str(example_dir / "runs" / "audit.db"))
    try:
        calls = connection.execute(
            "SELECT call_type, status, COUNT(*) FROM calls WHERE state_id IS NOT NULL GROUP BY 1, 2 ORDER BY 1"
        ).fetchall()
    finally:
        connection.close()
    assert calls == [("http", "success", 15), ("vector", "success", 5)]

    # A query embedded with another model never searches this collection.
    query = example_dir / "query_pipeline.yaml"
    query.write_text(
        query.read_text()
        .replace("depends_on:\n- name: index_corpus\n  settings: ./index_pipeline.yaml\n", "")
        .replace("model: smoke-model", "model: another-model")
    )
    with (
        respx.mock(assert_all_mocked=True) as router,
        pytest.raises(RuntimePreflightFailedError, match="built with openai_compatible model 'smoke-model'"),
    ):
        refused = router.post(f"{_EMBED_ENDPOINT}/embeddings").mock(side_effect=_fake_embeddings)
        bootstrap_and_run(query)
    assert refused.call_count == 0
