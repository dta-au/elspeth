# PR 05 · Full set_pipeline arguments

**Acceptance criterion** — Full replacement preserves authored presence and key order through strict and flat dispatch, custody and replay.

**Base and order** — `release/0.8.21` at `ffa7e672`. Run after PR 04 in the proposed series. Record the actual parent SHA before starting. Use a checkout-local Python 3.14 environment. Commands use Bash at the repository root. Source paths beginning with `web/` resolve under `src/elspeth/`. Other short source paths resolve under `src/elspeth/web/composer/`. [Setup and series index](implementation-plans.md)

## Implementation and parity checks

In `src/elspeth/web/composer/path_canonicalization.py`, `canonical_sink_local_paths` already returns `dict[str, JsonValue]`. Use that guarantee to narrow the per-index `canonical_out_options` accumulator in the candidate builder. Before replacing `raw_out_args`, test both JSON list input and any direct-call container shapes the parent admits. If field-presence metadata differs on either path, keep the raw presence check and narrow only the post-admission accumulator.

- [ ] In `tools/sessions.py`, type the downstream output-processing portion of `build_set_pipeline_candidate` from the admitted `SetPipelineArgumentsModel`. Preserve the raw argument view for order, hashes and authored presence. Specifically test missing `outputs[i].options` against an explicit empty object. Replace that raw presence read with model field-presence metadata only if both paths give the same repair guidance and stored state. Retire the soft `canonical_out_options` value once its producer proves the admitted option leaf type. Keep prepare/commit, blob custody and failed-candidate effects at their current positions.
- [ ] Compare strict and flat decoding, nested nulls, original key order, effects and audit records. Run the existing omitted-options repair test as well as the MCP sidecar tests.

```bash
.venv/bin/python -m pytest -n 0 tests/unit/web/composer/{test_set_pipeline_candidate,test_promote_set_pipeline,test_sparse_argument_presence,test_wire_decode,test_transcript_argument_order,test_wire_fidelity_matrix}.py tests/unit/web/composer/test_failure_schema_augmentation.py tests/unit/composer_mcp/test_call_tool_audit.py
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
