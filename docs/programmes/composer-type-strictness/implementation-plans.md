# ELSPETH #393 · Composer type strictness implementation plans

**Base** — `release/0.8.21` at `ffa7e6721e69d4ccedf51aa9a1ad01bb7ee738d2`. **Goal** — express the shapes Composer owns in Python types while preserving the release's model feedback, dispatch decisions, stored state and audit bytes. The scope below comes from the maintainer's brief. [Issue #393](https://github.com/dta-au/elspeth/issues/393) · [Base commit](https://github.com/dta-au/elspeth/commit/ffa7e6721e69d4ccedf51aa9a1ad01bb7ee738d2)

**Order** — land 1 → 2 → 3 → 4. Plan 5 covers the provider boundary. Plans 6 → 7 cover persisted state. Give each numbered plan its own reviewable change. For agent-assisted execution, use `superpowers:executing-plans` and the checkboxes below.

### Set up the release baseline

- [ ] Use an isolated checkout at the base SHA for the first change. Start subsequent changes from the integrated predecessor on the release line. Record `git rev-parse HEAD` each time. If the release tip advances, compare the touched files and regenerate the census on the new parent.
- [ ] In the checkout root, use a checkout-local virtual environment. Run the setup below before the first implementation. The Python 3.12 environment supplied with the older checkout cannot collect the release's tests.
- [ ] Read `CONTRIBUTING.md` under “Whole-tree gates” and the Composer invariants in `AGENTS.md`. The provider authors the pipeline and the tutorial exercises the ordinary Composer path.

```bash
uv sync --python 3.14 --frozen --all-extras
.venv/bin/python -c 'import sys, elspeth; print(sys.version, elspeth.__file__); assert sys.version_info[:2] == (3, 14)'
.venv/bin/python -m scripts.check_contracts
```

The live census matched the release pin. Within `src/elspeth/web/composer/` it measured **868 soft occurrences across 80 files and 23 boundary-parsed occurrences**. The whole-tree totals are **2,615 soft and 70 boundary-parsed**. The Composer source directory has an empty tree diff against `d565beb4`. The release does change session code, shared contracts, tests and the repo-wide census. Use the release's fixtures and baseline.

### Apply to every plan

Run its listed pytest command on the parent and again after the change. Capture the exit code and log from each invocation. Prefer existing fixtures. Where an observable case is missing, pin its actual parent output first. A temporary misspelled key or wrong value type in a typed producer should make mypy fail. Remove the mutation and verify the real change passes.

```bash
.venv/bin/python -m mypy src/ elspeth-lints/src/
.venv/bin/python -m scripts.check_contracts --write-census
git diff -- config/cicd/soft-mapping-census.yaml config/cicd/contracts-whitelist.yaml
.venv/bin/python -m scripts.check_contracts
.venv/bin/python -m ruff check src/ tests/ scripts/ examples/ elspeth-lints/src/
git diff --check
```

Review the census against the parent. Include the regenerated pin and remove only whitelist entries made stale by the conversion. Each PR should retire a real soft site in the chosen path. Annotating a raw input as an owned record, replacing `Any` with `object` throughout, or adding a cast to make a check pass earns no credit. Use `NotRequired` for an omittable key and a nullable value type for a key that can carry JSON null. Keep raw, admitted, redacted and persisted representations distinct wherever consumers observe the difference.

If a baseline comparison changes a serialized field, rejection, hash, or omission, identify the producer before proceeding. A type-only change should pass the parent's fixtures and hashes. Keep each plan independently revertible with its own census delta. Apply the repository's full-suite gate at integration when a change reaches shared contracts or its effects extend beyond the named tests.

### 1 · Argument-error feedback and audit

- [ ] In `tests/unit/web/composer/test_audit_arg_error_validation_errors.py` and `test_schema_gate_repair_signal.py`, trace a Pydantic rejection and a declared-schema rejection through the actual Composer tool-message and invocation-audit writers. Capture each path's own serialized output. Cover a plain error, an error with diagnostics, a repair instruction and an over-limit diagnostic set. Assert omission on the plain case, closed locations and messages, the existing truncation diagnostic above eight errors, and absence of a rejected canary value in both outputs.
- [ ] Declare a shared `CanonicalValidationDiagnostic` with `loc: list[str]`, `msg: str`, `type: str` in an import-safe contracts module. In `web/composer/audit.py` give both `canonicalize_pydantic_cause` and `canonicalize_schema_violations` the return type `list[CanonicalValidationDiagnostic] | None`. Type the local accumulator. Preserve location depth, truncation order and error-code vocabulary.
- [ ] In `web/composer/tool_error_payloads.py` give `arg_error_payload` an owned `TypedDict` return and accumulator with required `error: str`, plus `NotRequired[list[CanonicalValidationDiagnostic]]` and `NotRequired[str]` for `validation_errors` and `repair_instruction`. Preserve insertion order and the existing cause-first fallback. Follow the result through `tool_batch.py` and `session_tool.py`. Keep the shared audit callback broad enough for planner and commit callers that build different bodies. MCP uses its own error body.
- [ ] Run the following tests and the shared gates. Accept when both canonicalizers and the enclosing builder type-check, with byte parity at both outputs for each input path.

```bash
.venv/bin/python -m pytest -n 0 tests/unit/web/composer/{test_audit_arg_error_validation_errors,test_schema_gate_repair_signal,test_content_hash_argument_repair,test_compose_loop_audit_wiring}.py
```

### 2 · ToolResult envelope and validation blocks

- [ ] Use the key tuples in `web/composer/tool_result_envelope.py` as the specification. In `tools/_common.py`, give `_compute_validation_delta` a record with the four existing new/resolved error/warning lists of `ValidationEntryDict`. Type the validation block from its existing producers, including semantic contracts and graph repair suggestions.
- [ ] Give `ToolResult.to_dict(*, include_data: bool = True)` a `ToolResultPayload` return and typed accumulator. Its required keys are `success`, `validation`, `affected_nodes`, and `version`. Model the seven optional fields from `TOOL_RESULT_OPTIONAL_KEYS` with their emitted types. Reuse `ValidationGuidance`, `AppliedComponentEcho` and the current nested serializers. Place shared types where the import graph allows them. The envelope vocabulary module deliberately imports no web modules.
- [ ] Trace `to_dict` consumers in redaction, planner discovery, MCP and `pipeline_commit.py`. Model the commit-specific hash extension at its writer. Exercise success, failure, zero or populated validation delta, bounded validation, empty optional blocks, and `include_data=False`. Compare exact key order and values. Keep the declaration-selected response admission and the disclosure policy as independent checks.
- [ ] Run the envelope AST gate as well as runtime tests. If a typed construction is new to the walker, retain its negative controls for unknown keys and unreadable construction.

```bash
.venv/bin/python -m pytest -n 0 tests/unit/web/composer/{test_tool_result_envelope,test_tool_result_envelope_gate,test_tool_result_admission,test_tool_redaction_policy}.py tests/unit/composer_mcp/test_server.py
```

### 3 · Read-only pilot — list_models

- [ ] In `tools/generation.py`, follow `_execute_list_models` from `ListModelsArgumentsModel` to `_discovery_result`. Validation already exists. Use the admitted `provider` and `limit` downstream. Preserve the current catalog read order, default limit of 50, empty provider prefix and OpenRouter lookup.
- [ ] Type the producer's two dictionary variants. One carries `models: list[str]`, `count: int`, `truncated: bool`. The other carries `providers: dict[str, int]`, `total_models: int`, `hint: str`. Annotate the local `data` union. Reuse the existing `LIST_MODELS_RESPONSE_CONTRACT` and the `ModelListResponse` / `ModelProvidersResponse` models in `tools/_generation_responses.py` for admission and encoding. Keep raw dictionary construction if constructing a model earlier would change admission timing.
- [ ] Use deterministic catalogs to exercise an unfiltered summary, a truncated page, no matches, and invalid limits. Verify real producer bytes, cache readmission and rejection of corrupt producer data. Apply this pattern to the next read-only family only when the parent's census and a producer-to-consumer trace identify an owned soft site. Give each additional family a separate change.

```bash
.venv/bin/python -m pytest -n 0 tests/unit/web/composer/{test_generation_response_contracts,test_tools_discovery,test_tool_dispatch_boundary,test_tool_model_wire_parity}.py
```

### 4 · Mutation arguments — output first, full replacement last

- [ ] **4a, output mutations.** In `tools/outputs.py`, move the existing `_SetOutputArgumentsModel` validation into the registry adapter at the same point in the call sequence, then pass the admitted model to the business logic now in `_execute_set_output`. Find direct callers before changing its signature. Preserve their raw entry point with a single validating adapter if needed. Use `model_fields_set` for the `on_write_failure` decision. Cover a new sink, an existing sink with the route omitted, explicit null, and an explicit route. Keep plugin option keys open and use `JsonValue` only where the existing parser guarantees JSON. Verify web and MCP agree with their respective baseline errors and state updates.
- [ ] **4b, separate PR after 4a.** In `tools/sessions.py`, type the downstream output-processing portion of `build_set_pipeline_candidate` from the admitted `SetPipelineArgumentsModel`. Preserve the raw argument view for order, hashes and authored presence. Specifically test missing `outputs[i].options` against an explicit empty object. Replace that raw presence read with model field-presence metadata only if both paths give the same repair guidance and stored state. Retire the soft `canonical_out_options` value once its producer proves the admitted option leaf type. Keep prepare/commit, blob custody and failed-candidate effects at their current positions.
- [ ] Run 4a's tests below before stacking 4b. For 4b also compare the strict Web wrapper, flat semantic/MCP arguments, promoted-null handling and untouched nested nulls through replay. Verify tool-message order and hash inputs from the original arguments. Preserve schema-error versus failed-result behavior for each entry point.

```bash
.venv/bin/python -m pytest -n 0 tests/unit/web/composer/{test_tools_mutations,test_tool_dispatch_boundary,test_tool_argument_wire_parity}.py tests/unit/composer_mcp/{test_server,test_call_tool_audit}.py
.venv/bin/python -m pytest -n 0 tests/unit/web/composer/{test_set_pipeline_candidate,test_promote_set_pipeline,test_sparse_argument_presence,test_wire_decode,test_transcript_argument_order,test_wire_fidelity_matrix}.py
```

### 5 · Provider reasoning metadata after admission

- [ ] In `llm_response_parsing.py`, type the successful output of `_normalize_provider_artifact` and `_json_safe_provider_artifact` as `JsonValue`, including the value-free string sentinel. Type the recursive mapping accumulator as `dict[str, JsonValue]`. Exercise nested data, non-finite values, cycles, traversal bounds and a real LiteLLM object with Pydantic extra fields. Preserve the existing fallback and exceptions.
- [ ] Follow `_ReasoningMetadata` into `_AdmittedLLMProviderMetadata` in `_compose_loop_carriers.py`. Express the frozen representation of retained data with the actual tuple/read-only mapping types. Reuse the recursive frozen JSON type where compatible. Handle complete native thinking-block replay on its own existing path. Keep provider capture read-once, including the malformed-completion path that carries metadata into the audit.
- [ ] Verify equivalent metadata and replay for absent fields, valid native blocks, retained JSON and withheld artifacts. Keep the SDK request surface and the existing attribute-access inventory intact.

```bash
.venv/bin/python -m pytest -n 0 tests/unit/web/composer/{test_capture_llm_completion_boundary,test_compose_loop_llm_audit,test_reasoning_credential_scrub}.py tests/unit/web/test_sessions_composer_attribute_contracts.py
```

### 6 · Persisted composition writer

- [ ] In `web/composer/state.py`, type the dictionaries assembled by `CompositionState.to_dict`. Define record types for metadata, source, node, edge and output, then the top-level `CompositionStatePayload` with `version`, `metadata`, `sources`, `nodes`, `edges`, and `outputs`. Derive presence from assignments in this writer. For example, a node always writes `on_error` even when null, while `description` is emitted only when present. Reuse existing component types when their emitted keys and value representations agree.
- [ ] Preserve thawing, fresh containers and source/branch iteration order. Treat plugin-specific options as extensible. Use the stored projection for proposal and content hashing. The public/redacted composition and lowered YAML have their own contracts.
- [ ] Pin exact parent bytes and existing content hashes for an empty state, multiple ordered sources, a collector, a row union, and optional fields. Check YAML and proposal serialization through their actual consumers. Keep the current reader callable throughout this PR.

```bash
.venv/bin/python -m pytest -n 0 tests/unit/web/composer/{test_state_serialisation_contract,test_sources_authority_hashing,test_coalesce_authority_hashing,test_row_union_authority_hashing,test_yaml_generator,test_pipeline_proposal}.py
```

### 7 · Persisted readers and proposal restore

- [ ] Trace `CompositionState.from_dict` and the nested spec readers from `web/sessions/converters.py::state_from_record`, the HTTP state-import route and `web/composer/pipeline_proposal.py::restore_owned_composition_state_authority`. Record their accepted input shapes and failure types separately. Use the writer's contract for owned output. Use the caller's actual representation at each read boundary.
- [ ] Start with one nested spec reader and follow through to the top-level constructor. Preserve plural `sources` precedence, fallback to singular `source` on currently supported inputs, initial empty collections, and the existing freeze operation. Preserve ordinary-reader normalization and the proposal restorer's stricter byte-bound checks. A blanket strict parser would change these two callers differently.
- [ ] Test a current row, a legacy singular-source row, conflicting singular/plural inputs, written-out optional nulls, unknown fields and corrupt metadata. Compare successful restore and rejection against the parent for each consumer. Check that failed proposal acceptance leaves the database untouched. Finish with a writer→reader→writer test for current canonical records and the existing hash fixtures.

```bash
.venv/bin/python -m pytest -n 0 tests/unit/web/composer/{test_state,test_state_serialisation_contract,test_pipeline_proposal}.py tests/unit/web/sessions/{test_completion_gate_roundtrip,test_composer_proposal_authority}.py tests/unit/web/sessions/routes/composer/test_state_import_json_values.py
```

The series is ready to close when each shipped family has a typed producer and consumer, the per-PR gates pass on Python 3.14, and the release fixtures still describe the bytes and refusals observed at the actual boundaries. Record the residual soft sites by owner and reason in the issue handoff. The initial 868 includes open maps and intentional parse boundaries are counted separately.
