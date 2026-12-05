# ELSPETH #393 · Composer type strictness implementation plans

**Base** — `release/0.8.21` at `ffa7e6721e69d4ccedf51aa9a1ad01bb7ee738d2`. **Goal** — express the shapes Composer owns in Python types while preserving the release's model feedback, dispatch decisions, stored state and audit bytes. The scope below comes from the maintainer's brief. [Issue #393](https://github.com/dta-au/elspeth/issues/393) · [Base commit](https://github.com/dta-au/elspeth/commit/ffa7e6721e69d4ccedf51aa9a1ad01bb7ee738d2)

## Execution order

The saved-state contract changed during implementation under the pre-1.0 compatibility policy. The current writer defines the supported snapshot format. The earlier acceptance criteria for malformed and singular stored records in plans 07–09 are historical. The release notes describe the upgrade impact. [Remaining contracts](10-remaining-contracts.md) · [Upgrade notes](../../../CHANGELOG.md)

1. [Argument-error payloads](01-argument-errors.md) — Both rejection sources produce typed diagnostics. For each source, the model feedback string, audit canonical JSON and result hash equal their respective parent fixtures.
2. [ToolResult envelope](02-tool-result.md) — Every ToolResult emitted by the parent retains its required fields, conditional fields and order, including through planner and redaction consumers.
3. [Read-only list_models pilot](03-list-models.md) — Filtered model lists and provider summaries have typed producer records, with identical bytes after admission and cache readmission.
4. [Admitted set_output arguments](04-set-output.md) — The output mutation core takes the admitted model. New and existing sinks retain the release’s failure-routing behavior for explicit, omitted and null choices.
5. [Full set_pipeline arguments](05-set-pipeline.md) — Full replacement preserves authored presence and key order through strict and flat dispatch, custody and replay.
6. [Provider reasoning metadata](06-provider-metadata.md) — Provider reasoning data has a precise type at the first owned JSON representation and retains its release replay and withholding behavior.
7. [CompositionState writer](07-state-writer.md) — The writer emits typed, fresh containers. The parent’s canonical state bytes and proposal hashes pass without fixture updates.
8. [CompositionState readers](08-state-readers.md) — Current and supported legacy inputs preserve the parent’s restore decisions, output, and refusal side effects.

Start each PR from its integrated predecessor. The persisted reader depends on the writer in PR 07. Apply additional result families in individual changes following the PR 03 pattern.

## Setup

- [ ] Use an isolated checkout at the base SHA for the first change. Start subsequent changes from the integrated predecessor on the release line. Record `git rev-parse HEAD` each time. If the release tip advances, compare the touched files and regenerate the census on the new parent.
- [ ] In the checkout root, use a checkout-local virtual environment. Run the setup below before the first implementation. The Python 3.12 environment supplied with the older checkout cannot collect the release's tests.
- [ ] Read `CONTRIBUTING.md` under “Whole-tree gates” and the Composer invariants in `AGENTS.md`. The provider authors the pipeline and the tutorial exercises the ordinary Composer path.

```bash
uv sync --python 3.14 --frozen --all-extras
.venv/bin/python -c 'import sys, elspeth; print(sys.version, elspeth.__file__); assert sys.version_info[:2] == (3, 14)'
.venv/bin/python -m scripts.check_contracts
```

The live census matched the release pin. Within `src/elspeth/web/composer/` it measured **868 soft occurrences across 80 files and 23 boundary-parsed occurrences**. The whole-tree totals are **2,615 soft and 70 boundary-parsed**. The Composer source directory has an empty tree diff against `d565beb4`. The release does change session code, shared contracts, tests and the repo-wide census. Use the release's fixtures and baseline.


## Completion

Each plan includes its focused pytest invocation, strict mypy and census commands. Record the parent and candidate totals and the tested commit for each PR. Close the series with the accepted families, their measured reduction, and the ownership of residual open JSON or boundary inputs.
