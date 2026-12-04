# PR 02 · ToolResult envelope

**Acceptance criterion** — Every ToolResult emitted by the parent retains its required fields, conditional fields and order, including through planner and redaction consumers.

**Base and order** — `release/0.8.21` at `ffa7e672`. Run after PR 01 in the proposed series. Record the actual parent SHA before starting. Use a checkout-local Python 3.14 environment. Commands use Bash at the repository root. Source paths beginning with `web/` resolve under `src/elspeth/`. Other short source paths resolve under `src/elspeth/web/composer/`. [Setup and series index](implementation-plans.md)

## Implementation and parity checks

Start with the closed validation-delta block. Carry its type into the envelope. For `data`, follow `include_data` and the actual thawed representation through the existing serializer before choosing the field type. A frozen in-memory mapping and a mutable wire dictionary have different value contracts. Preserve the two post-dispatch fields `pipeline_content_hash_schema` and `pipeline_content_hash` at the commit writer.

- [ ] Use the key tuples in `web/composer/tool_result_envelope.py` as the specification. In `tools/_common.py`, give `_compute_validation_delta` a record with the four existing new/resolved error/warning lists of `ValidationEntryDict`. Type the validation block from its existing producers, including semantic contracts and graph repair suggestions.
- [ ] Give `ToolResult.to_dict(*, include_data: bool = True)` a `ToolResultPayload` return and typed accumulator. Its required keys are `success`, `validation`, `affected_nodes`, and `version`. Model the seven optional fields from `TOOL_RESULT_OPTIONAL_KEYS` with their emitted types. Reuse `ValidationGuidance`, `AppliedComponentEcho` and the current nested serializers. Place shared types where the import graph allows them. The envelope vocabulary module deliberately imports no web modules.
- [ ] Trace `to_dict` consumers in redaction, planner discovery, MCP and `pipeline_commit.py`. Model the commit-specific hash extension at its writer. Exercise success, failure, zero or populated validation delta, bounded validation, empty optional blocks, and `include_data=False`. Compare exact key order and values. Keep the declaration-selected response admission and the disclosure policy as independent checks.
- [ ] Run the envelope AST gate as well as runtime tests. If a typed construction is new to the walker, retain its negative controls for unknown keys and unreadable construction.

```bash
.venv/bin/python -m pytest -n 0 tests/unit/web/composer/{test_tool_result_envelope,test_tool_result_envelope_gate,test_tool_result_admission,test_tool_redaction_policy}.py tests/unit/composer_mcp/test_server.py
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
