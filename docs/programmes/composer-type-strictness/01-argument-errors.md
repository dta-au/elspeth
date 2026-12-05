# PR 01 · Argument-error payloads

**Acceptance criterion** — Both rejection sources produce typed diagnostics. For each source, the model feedback string, audit canonical JSON and result hash equal their respective parent fixtures.

**Base and order** — `release/0.8.21` at `ffa7e672`. Start at the pinned release. Record the actual parent SHA before starting. Use a checkout-local Python 3.14 environment. Commands use Bash at the repository root. Source paths beginning with `web/` resolve under `src/elspeth/`. Other short source paths resolve under `src/elspeth/web/composer/`. [Setup and series index](implementation-plans.md)

## Implementation and parity checks

Use `src/elspeth/contracts/composer_audit.py` for the shared diagnostic and `src/elspeth/web/composer/tool_error_payloads.py` for the local `ComposerArgErrorPayload`. On this base the two canonicalizer return annotations, one diagnostic-list accumulator, the envelope return and its accumulator give five concrete census targets.

Use the existing `_compose_arg_error` test helper for declared-schema failures and a promoted handler’s chained Pydantic error for model-validation failures. In each case compare the exact `role=tool` content with its captured parent string, and compare the invocation’s `result_canonical`, `result_hash`, category and `version_after` with their parent values. Time and latency are run-specific. An extra root property exercises repair guidance. A missing cause with no schema violations exercises omission. Check eight versus nine errors and the four-component location bound.

- [ ] In `tests/unit/web/composer/test_audit_arg_error_validation_errors.py` and `test_schema_gate_repair_signal.py`, trace a Pydantic rejection and a declared-schema rejection through the actual Composer tool-message and invocation-audit writers. Capture each path's own serialized output. Cover a plain error, an error with diagnostics, a repair instruction and an over-limit diagnostic set. Assert omission on the plain case, closed locations and messages, the existing truncation diagnostic above eight errors, and absence of a rejected canary value in both outputs.
- [ ] Declare a shared `CanonicalValidationDiagnostic` with `loc: list[str]`, `msg: str`, `type: str` in the Composer audit contracts module. In `web/composer/audit.py` give both `canonicalize_pydantic_cause` and `canonicalize_schema_violations` the return type `list[CanonicalValidationDiagnostic] | None`. Type the local accumulator. Preserve location depth, truncation order and error-code vocabulary.
- [ ] In `web/composer/tool_error_payloads.py` give `arg_error_payload` an owned `TypedDict` return and accumulator with required `error: str`, plus `NotRequired[list[CanonicalValidationDiagnostic]]` and `NotRequired[str]` for `validation_errors` and `repair_instruction`. Preserve insertion order and the existing cause-first fallback. Follow the result through `tool_batch.py` and `session_tool.py`. Keep the shared audit callback broad enough for planner and commit callers that build different bodies. MCP uses its own error body.
- [ ] Run the following tests and the shared gates. Accept when both canonicalizers and the enclosing builder type-check, with byte parity at both outputs for each input path.

```bash
.venv/bin/python -m pytest -n 0 tests/unit/web/composer/{test_audit_arg_error_validation_errors,test_schema_gate_repair_signal,test_content_hash_argument_repair,test_compose_loop_audit_wiring}.py
```

## PR verification

Run the focused pytest command on the parent and again after the change. Capture the exit code and log from each invocation. Prefer existing fixtures. Where an observable case is missing, pin its actual parent output first. A temporary misspelled key or wrong value type in a typed producer should make mypy fail. Remove the mutation and verify the real change passes.

```bash
.venv/bin/python -m mypy src/ elspeth-lints/src/
.venv/bin/python -m scripts.check_contracts --write-census
git diff -- config/cicd/soft-mapping-census.yaml config/cicd/contracts-whitelist.yaml
.venv/bin/python -m scripts.check_contracts
.venv/bin/python -m ruff check src/ tests/ scripts/ examples/ elspeth-lints/src/
git diff --check
```

Review the census against the parent. Include the regenerated pin and remove only whitelist entries made stale by the conversion. Record the parent and candidate soft totals for the touched Composer files. Accept a PR when their sum falls, the listed producer has a concrete owned type, and every moved census row is explained. Check the boundary column separately. Annotating a raw input as an owned record, replacing `Any` with `object` throughout, or adding a cast to make a check pass earns no credit. Use `NotRequired` for an omittable key and a nullable value type for a key that can carry JSON null. Keep raw, admitted, redacted and persisted representations distinct wherever consumers observe the difference.

If a baseline comparison changes a serialized field, rejection, hash, or omission, identify the producer before proceeding. A type-only change should pass the parent's fixtures and hashes. Keep each plan independently revertible with its own census delta. Apply the repository's full-suite gate at integration when a change reaches shared contracts or its effects extend beyond the named tests.
