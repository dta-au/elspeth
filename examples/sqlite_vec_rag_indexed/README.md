# Local RAG with automated indexing (SQLite + sqlite-vec)

Builds a local vector collection from a CSV corpus and retrieves context for
each question from it, offline, with no server and no model download:

1. **Indexing pipeline** (`index_pipeline.yaml`): reads `documents.csv` and
   writes each row into the collection `science-facts-indexed` with the
   `sqlite_vec_index` sink.
2. **Query pipeline** (`query_pipeline.yaml`): runs the indexing pipeline first
   through `depends_on`, then retrieves the three best chunks for each question
   in `questions.csv` with the `sqlite_vec_search` transform.

Retrieval only: add an `llm` transform after `retrieve` when an answer is
required.

## Run

Needs the optional `sqlite-vec` extra (`uv pip install -e ".[sqlite-vec]"`;
`[all]` includes it).

```bash
elspeth run --settings examples/sqlite_vec_rag_indexed/query_pipeline.yaml --execute
```

Both runs share `runs/audit.db`. The store is one SQLite file,
`vector_store/vectors.sqlite3`, created on the first run; `examples/reset.sh`
removes it.

## What happens

1. `depends_on` runs `index_pipeline.yaml`: 10 documents, each embedded and
   upserted by `doc_id` (a rerun replaces them). `topic` and `subtopic` are
   stored as citation metadata.
2. Before the first question, the query run checks the collection under an
   audited preflight operation: it refuses a missing or empty collection, and
   one whose vectors were built with a different `embedding` block.
3. Each of the 5 questions is embedded the same way and matched against the
   collection; `sci__rag_context`, `sci__rag_score`, `sci__rag_count` and
   `sci__rag_sources` are added to the row and written to
   `output/results.jsonl`. A question with no hit at or above `min_score` goes
   to `output/quarantined.jsonl`.

Every search and the readiness check are recorded as `vector` calls in the
audit trail, so `elspeth run --replay` reproduces the results without the
`vector_store/` folder.

## The embedding is lexical

This example uses `embedding: {provider: hashing}`, a built-in, deterministic bag-of-words
embedder: a question scores by the words it shares with a document, not by
meaning. "What causes earthquakes?" finds the earthquakes document; "Why does
the ground shake?" does not. The index sink and the search transform must use
the same `embedding` block; larger `dimensions` reduce hash collisions.

## Searching by meaning

For semantic search, point both pipelines at an OpenAI-compatible embeddings
service that you, the operator, configure (a hosted one, or a local server on
loopback). This variant is not part of the offline example run. In the index
pipeline, an `embedding` transform adds each document's vector, and the sink
stores it:

```yaml
transforms:
  - name: embed
    plugin: embedding
    input: source_out
    on_success: output
    on_error: discard
    options:
      text_field: text_content
      output_field: text_vector
      embedding:
        provider: openai_compatible
        endpoint: https://embeddings.example.com/v1
        model: text-embedding-3-small
        dimensions: 1536
        api_key: ${EMBEDDING_API_KEY}   # an environment secret; a literal key is refused
      schema: {mode: observed}

sinks:
  output:
    plugin: sqlite_vec_index
    options:
      # collection and persist_directory as above
      embedding: {provider: openai_compatible, model: text-embedding-3-small, dimensions: 1536}
      field_mapping: {id_field: doc_id, content_field: text_content, vector_field: text_vector}
      schema: {mode: observed}   # the rows now carry text_vector, which the fixed schema above does not list
```

The source's `on_success` then names the transform's input (`input: source_out`
above) instead of `output`.

The query pipeline's `sqlite_vec_search` takes the same `embedding` block as
the transform. It makes one recorded call per question. The collection records
the model and size it was built with, and a search with any other embedding is
refused before the first question.

## Sharing a store

The store file is opened by every process that needs it: several workers of
one run, or a query run while another run indexes, read it at once, and
writes take the file's lock in turn. A search compares the question with
every stored document, so the store suits up to a few tens of thousands of
documents.

## Files

- `documents.csv` — reference corpus (10 documents)
- `questions.csv` — questions (5)
- `index_pipeline.yaml` — CSV to `sqlite_vec_index`
- `query_pipeline.yaml` — `depends_on` the index, then `sqlite_vec_search`
- `vector_store/` — the store file (created on first run, gitignored)
- `runs/audit.db` — audit trail shared by both pipelines
- `output/results.jsonl`, `output/quarantined.jsonl` — results
