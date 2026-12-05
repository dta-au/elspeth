# PR 08 · CompositionState readers

**Acceptance criterion** — Current and supported legacy inputs preserve the parent’s restore decisions, output, and refusal side effects.

**Base and order** — `release/0.8.21` at `ffa7e672`. Run after PR 07 in the proposed series. Record the actual parent SHA before starting. Use a checkout-local Python 3.14 environment. Commands use Bash at the repository root. Source paths beginning with `web/` resolve under `src/elspeth/`. Other short source paths resolve under `src/elspeth/web/composer/`. [Setup and series index](implementation-plans.md)

## Implementation and parity checks

Use an explicit matrix of payload, entry point and expected result. Exercise plural sources alone, a legacy singular source alone, empty plural plus singular, both nonempty, and malformed stored metadata. Use the release reader as the oracle for each. Separately exercise canonical restore with an extra field and a written-out optional null. Pin the exact refusal or restore result at that entry point before changing the annotation.

- [ ] Trace `CompositionState.from_dict` and the nested spec readers from `web/sessions/converters.py::state_from_record`, the HTTP state-import route and `web/composer/pipeline_proposal.py::restore_owned_composition_state_authority`. Record their accepted input shapes and failure types separately. Use the writer's contract for owned output. Use the caller's actual representation at each read boundary.
- [ ] Start with one nested spec reader and follow through to the top-level constructor. Preserve plural `sources` precedence, fallback to singular `source` on currently supported inputs, initial empty collections, and the existing freeze operation. Preserve ordinary-reader normalization and the proposal restorer's stricter byte-bound checks. A blanket strict parser would change these two callers differently.
- [ ] Test a current row, a legacy singular-source row, conflicting singular/plural inputs, written-out optional nulls, unknown fields and corrupt metadata. Compare successful restore and rejection against the parent for each consumer. Check that failed proposal acceptance leaves the database untouched. Finish with a writer→reader→writer test for current canonical records and the existing hash fixtures.

```bash
.venv/bin/python -m pytest -n 0 tests/unit/web/composer/{test_state,test_state_serialisation_contract,test_pipeline_proposal}.py tests/unit/web/sessions/{test_completion_gate_roundtrip,test_composer_proposal_authority}.py tests/unit/web/sessions/routes/composer/test_state_import_json_values.py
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
