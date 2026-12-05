# PR 07 · CompositionState writer

**Acceptance criterion** — The writer emits typed, fresh containers. The parent’s canonical state bytes and proposal hashes pass without fixture updates.

**Base and order** — `release/0.8.21` at `ffa7e672`. Run after PR 06 in the proposed series. Record the actual parent SHA before starting. Use a checkout-local Python 3.14 environment. Commands use Bash at the repository root. Source paths beginning with `web/` resolve under `src/elspeth/`. Other short source paths resolve under `src/elspeth/web/composer/`. [Setup and series index](implementation-plans.md)

## Implementation and parity checks

For each source, node, edge and output record, read the actual assignment order in `CompositionState.to_dict`. Add or reuse a test that mutates a returned options container and verifies that the frozen state and its next serialization remain identical. In the writer PR, use the base reader for compatibility checks.

- [ ] In `web/composer/state.py`, type the dictionaries assembled by `CompositionState.to_dict`. Define record types for metadata, source, node, edge and output, then the top-level `CompositionStatePayload` with `version`, `metadata`, `sources`, `nodes`, `edges`, and `outputs`. Derive presence from assignments in this writer. For example, a node always writes `on_error` even when null, while `description` is emitted only when present. Reuse existing component types when their emitted keys and value representations agree.
- [ ] Preserve thawing, fresh containers and source/branch iteration order. Treat plugin-specific options as extensible. Use the stored projection for proposal and content hashing. The public/redacted composition and lowered YAML have their own contracts.
- [ ] Pin exact parent bytes and existing content hashes for an empty state, multiple ordered sources, a collector, a row union, and optional fields. Check YAML and proposal serialization through their actual consumers. Keep the current reader callable throughout this PR.

```bash
.venv/bin/python -m pytest -n 0 tests/unit/web/composer/{test_state_serialisation_contract,test_sources_authority_hashing,test_coalesce_authority_hashing,test_row_union_authority_hashing,test_yaml_generator,test_pipeline_proposal}.py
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
