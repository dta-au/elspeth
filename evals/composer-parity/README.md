# Composer Capability Parity — canonical fixture corpus

This directory holds the deterministic fixture corpus that drives Composer
capability verification. Each fixture is authored through the freeform path
and checked against its committed graph and runtime assertions.

## What is here

- `fixtures/*.json` — ten canonical topology fixtures, one per capability
  class (linear transform, conditional gate, multi-output, fork/coalesce,
  correlated row union, multi-source queue, aggregation, row expansion, error
  routing, structured LLM). Each fixture records:
  - `intent` — a plain-language outcome request (no composer tool-call order).
  - `canonical_arguments` — a VALID `set_pipeline` payload that validates against
    `SetPipelineArgumentsModel` (`src/elspeth/web/composer/redaction.py`) and
    references only plugins available to a trained operator.
  - `semantic_expectations` — the node/edge/output shape the Composer must
    derive. Semantic attributes are preserved while generated identifiers
    and ordering are canonicalized for comparison.
  - `runtime_assertions` — behavioural claims the executed graph must satisfy.
- `fixtures/two_llm_colour.csv` — the exact ten-row colour palette input for the
  two-LLM split/merge live-acceptance scenario.
- `fixtures/two_llm_colour_request.txt` — the outcome-only request for that
  scenario (the in-prose upload filename is normalized to `two_llm_colour.csv`
  so the request is stable and independent of the historical run sheet).

## Validation scope

`tests/unit/evals/composer_parity/test_fixtures.py` loads every fixture and
validates each `canonical_arguments` payload structurally with
`SetPipelineArgumentsModel.model_validate` **plus** plugin availability against
`PolicyCatalogView.for_trained_operator` and its availability lookups. Full
committed-graph validation (`validate_composition_state`) is the costlier
alternative and belongs to the real-path matrix, where the
args -> `CompositionState` conversion inside the session-bound
`_execute_set_pipeline` handler is exercised end to end.

## Real-path assumptions

The real-path matrix (`tests/integration/web/composer/parity/`) drives these
fixtures through the real freeform production path (web plugin
policy, operator-profile lowering, audited `set_pipeline`), which imposes two
authoring-form requirements beyond structural argument validation:

- **Fresh-session planning.** Each fixture expresses the desired outcome as a
  build request. The freeform service selects the planner when the persisted
  session has a structurally empty graph and the current message has an ID.
- **`structured_llm` uses the web operator-profile form.** Its `llm` node is
  authored with `profile: "task-role"` plus public safe options (`queries`,
  `prompt_template`, `schema`, `required_input_fields`) — the
  private `provider` / `model` / `api_key` / `temperature` / retry knobs are supplied by the
  operator profile at lowering. The real-path harness and any live run must
  configure an LLM profile aliased `task-role`. The harness sets temperature
  `0.0` on that operator profile; live profiles should configure sampling only
  when their deployment supports it. The multi-query retry budget
  is injected by profile lowering (`_LLMProfileResolver.lower_options`). The
  source declares a fixed schema so the field contract to the LLM's declared
  `required_input_fields` is satisfiable at config time.
- **`batch_stats` aggregations declare `output_mode: "transform"`.** The
  `aggregation` and `row_expansion` fixtures set `output_mode: "transform"` on
  their `batch_stats` node. This is faithful to the runtime `OutputMode`
  default and makes the expected output contract explicit.

Queue fan-in, require-all coalesce, correlated require-all row union, and
cross-sink write-failure fallback remain explicit real-path regressions.

## Verify an exported colour run

Collect evidence for one deployed revision separately. From the repository
root, verify the exported files offline with the revision name used in the
manifest and as the evidence subdirectory.

```bash
python evals/composer-parity/live_acceptance.py verify \
  --evidence-dir "$ELSPETH_EVAL_EVIDENCE_DIR" --revision "$ELSPETH_EVAL_REVISION"
```

The revision directory must contain `manifest.json`, `graph.json`,
`run_llm_calls.json`, `run_accounting.json`, `business_output.json`, and
`input_identities.json`. The verifier checks evidence hygiene, recorded
provider calls, graph structure, terminal accounting, and the colour output.
It exits successfully only when all checks pass. Harnesses with an in-memory
bundle can call `export_evidence(evidence_dir, revision, document)` to redact
and write the files in a fresh revision directory.

## Byte canonicalization

Both colour files are pinned to **LF newlines, UTF-8 with no BOM, and exactly
one trailing newline**. The SHA-256 values below are computed against that
pinned byte form so the hash gate is not a platform-dependent flake. The hashes
protect test-input integrity, not a plan version. Regenerate them only if the
pinned byte content of the file itself changes.

| File | SHA-256 |
| --- | --- |
| `two_llm_colour.csv` | `067f0ffeb6a349fc33c1ce2f65cac65dcb37eb3bdd30ef8ca2670439238ba702` |
| `two_llm_colour_request.txt` | `11167a51a653a5851c82c85f4b73011c29cd375d91924feeae12e1a349191785` |

Verify locally:

```bash
sha256sum evals/composer-parity/fixtures/two_llm_colour.csv \
          evals/composer-parity/fixtures/two_llm_colour_request.txt
```
