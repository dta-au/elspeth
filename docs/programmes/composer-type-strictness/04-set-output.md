# PR 04 · Admitted set_output arguments

**Acceptance criterion** — The output mutation core takes the admitted model. New and existing sinks retain the release’s failure-routing behavior for explicit, omitted and null choices.

**Base and order** — `release/0.8.21` at `ffa7e672`. Run after PR 03 in the proposed series. Record the actual parent SHA before starting. Use a checkout-local Python 3.14 environment. Commands use Bash at the repository root. Source paths beginning with `web/` resolve under `src/elspeth/`. Other short source paths resolve under `src/elspeth/web/composer/`. [Setup and series index](implementation-plans.md)

## Implementation and parity checks

On the release base, `_handle_set_output` calls `_execute_set_output` with raw arguments. Move its existing validation call across that single function boundary. Give `_execute_set_output` the parameter `validated: _SetOutputArgumentsModel` and retain its `ToolResult` return. Preserve the existing model definition and `model_fields_set`. This retires the soft parameter on the core while retaining the tool registry’s input signature.

- [ ] In `tools/outputs.py`, move the existing `_SetOutputArgumentsModel` validation into the registry adapter at the same point in the call sequence, then pass the admitted model to the business logic now in `_execute_set_output`. Find direct callers before changing its signature. Preserve their raw entry point with a single validating adapter if needed. Use `model_fields_set` for the `on_write_failure` decision. Cover a new sink, an existing sink with the route omitted, explicit null, and an explicit route. Keep plugin option keys open and use `JsonValue` only where the existing parser guarantees JSON. Verify web and MCP agree with their respective baseline errors and state updates.
- [ ] Compare success, recoverable failure and argument errors through both entry points. Run on the parent and candidate.

```bash
.venv/bin/python -m pytest -n 0 tests/unit/web/composer/{test_tools_mutations,test_tool_dispatch_boundary,test_tool_argument_wire_parity}.py tests/unit/composer_mcp/{test_server,test_call_tool_audit}.py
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
