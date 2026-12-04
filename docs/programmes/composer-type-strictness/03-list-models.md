# PR 03 · Read-only list_models pilot

**Acceptance criterion** — Filtered model lists and provider summaries have typed producer records, with identical bytes after admission and cache readmission.

**Base and order** — `release/0.8.21` at `ffa7e672`. Run after PR 02 in the proposed series. Record the actual parent SHA before starting. Use a checkout-local Python 3.14 environment. Commands use Bash at the repository root. Source paths beginning with `web/` resolve under `src/elspeth/`. Other short source paths resolve under `src/elspeth/web/composer/`. [Setup and series index](implementation-plans.md)

## Implementation and parity checks

Use the existing two response variants in `_generation_responses.py` as the wire-shape reference. Exercise the existing `test_real_producers_preserve_frozen_baseline_bytes_and_readmit` for both list-model cases. A page limited to one match still reports the full match count. A missing limit defaults to 50, and a boolean limit takes the existing argument-error path.

- [ ] In `tools/generation.py`, follow `_execute_list_models` from `ListModelsArgumentsModel` to `_discovery_result`. Validation already exists. Use the admitted `provider` and `limit` downstream. Preserve the current catalog read order, default limit of 50, empty provider prefix and OpenRouter lookup.
- [ ] Type the producer's two dictionary variants. One carries `models: list[str]`, `count: int`, `truncated: bool`. The other carries `providers: dict[str, int]`, `total_models: int`, `hint: str`. Annotate the local `data` union. Reuse the existing `LIST_MODELS_RESPONSE_CONTRACT` and the `ModelListResponse` / `ModelProvidersResponse` models in `tools/_generation_responses.py` for admission and encoding. Keep raw dictionary construction if constructing a model earlier would change admission timing.
- [ ] Use deterministic catalogs to exercise an unfiltered summary, a truncated page, no matches, and invalid limits. Verify real producer bytes, cache readmission and rejection of corrupt producer data. Apply this pattern to the next read-only family only when the parent's census and a producer-to-consumer trace identify an owned soft site. Give each additional family a separate change.

```bash
.venv/bin/python -m pytest -n 0 tests/unit/web/composer/{test_generation_response_contracts,test_tools_discovery,test_tool_dispatch_boundary,test_tool_model_wire_parity}.py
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
