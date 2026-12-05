# PR 06 · Provider reasoning metadata

**Acceptance criterion** — Provider reasoning data has a precise type at the first owned JSON representation and retains its release replay and withholding behavior.

**Base and order** — `release/0.8.21` at `ffa7e672`. Run after PR 05 in the proposed series. Record the actual parent SHA before starting. Use a checkout-local Python 3.14 environment. Commands use Bash at the repository root. Source paths beginning with `web/` resolve under `src/elspeth/`. Other short source paths resolve under `src/elspeth/web/composer/`. [Setup and series index](implementation-plans.md)

## Implementation and parity checks

Use a real SDK object and a Pydantic model storing extra fields for the success controls. The bounded diagnostic JSON and native thinking blocks have different consumers. Validate each at its existing point. Cover the data-less artifact sentinel with the existing LLM audit case, along with the read-once metadata test.

- [ ] In `llm_response_parsing.py`, type the successful output of `_normalize_provider_artifact` and `_json_safe_provider_artifact` as `JsonValue`, including the value-free string sentinel. Type the recursive mapping accumulator as `dict[str, JsonValue]`. Exercise nested data, non-finite values, cycles, traversal bounds and a real LiteLLM object with Pydantic extra fields. Preserve the existing fallback and exceptions.
- [ ] Follow `_ReasoningMetadata` into `_AdmittedLLMProviderMetadata` in `_compose_loop_carriers.py`. Express the frozen representation of retained data with the actual tuple/read-only mapping types. Reuse the recursive frozen JSON type where compatible. Handle complete native thinking-block replay on its own existing path. Keep provider capture read-once, including the malformed-completion path that carries metadata into the audit.
- [ ] Verify equivalent metadata and replay for absent fields, valid native blocks, retained JSON and withheld artifacts. Keep the SDK request surface and the existing attribute-access inventory intact.

```bash
.venv/bin/python -m pytest -n 0 tests/unit/web/composer/{test_capture_llm_completion_boundary,test_compose_loop_llm_audit,test_reasoning_credential_scrub}.py tests/unit/web/test_sessions_composer_attribute_contracts.py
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
