# Contributing to ELSPETH

Thanks for your interest in contributing to ELSPETH! This document covers the basics for getting started.

## Development Setup

Install Python 3.14, `uv`, Node.js 24, and npm 11. The repository's
`.node-version`, `package.json`, and lockfiles are the toolchain authority.

```bash
git clone https://github.com/dta-au/elspeth.git && cd elspeth
uv sync --frozen --all-extras
source .venv/bin/activate

# Azure Blob integration tests require the Azurite emulator
npm ci

# Web Composer changes also require the separately locked frontend tree
npm --prefix src/elspeth/web/frontend ci
```

Use `uv` for Python package management and `npm ci` for both locked JavaScript
trees. Do not use `pip` directly or refresh a lockfile as an incidental setup
step.

The real TLS/browser integration acceptance tests also require a provisioned
Caddy 2.11.6 executable on `PATH`, the existing OpenSSL certificate tool, and the
checkout-local frontend/browser prerequisites. CI provisions these test tools;
local contributors must provision them before running that selection. Missing
tools fail acceptance. CI pins the official Caddy release archive and its
SHA256; Debian Bookworm's Caddy 2.6.2 cannot run the buffering and idle-cutoff
controls. Caddy is not an ELSPETH runtime dependency.

For the repository-specific Caddy/systemd development install, follow
[Caddy development install refresh](docs/runbooks/caddy-development-refresh.md).

## Running Quality Checks

Before a commit, run the checks your change can reach (the tests for the
code you touched, ruff and mypy on the changed files, and every whole-tree
gate whose inputs it could change; see AGENTS.md § Test Verification Policy)
and let the pre-commit hooks pass. The full checks below run on the release
branch before a release:

```bash
# Tests
.venv/bin/python -m pytest tests/ -v

# Type checking
.venv/bin/python -m mypy src/

# Linting
.venv/bin/python -m ruff check src/

# Config contracts verification with the base CI uses for branch pushes
.venv/bin/python -m scripts.check_contracts --census-base "$(git merge-base HEAD refs/remotes/origin/main)"
```

The root suite is scoped to `testpaths = ["tests"]`, so it does **not** cover
`gateway/`. That package (`elspeth-llm-gateway`) is standalone, with its own
`pyproject.toml` and test suite; if you change it, run its tests from
`gateway/` as well.

GitHub Actions uses self-hosted runners for every workflow. Automated CI,
release, website and mutation-testing jobs use the local labels
`self-hosted, Linux, X64, nyx-ci, trusted`; there is no automatic fallback. A
copy of the repository can run its CI on GitHub's runners by setting the
repository variable `ELSPETH_CI_RUNNERS` to `github`.
Manual live-provider acceptance retains its specialized self-hosted cloud
runners because it proves ECS execution and managed-identity behavior.
Pull requests from repository branches run locally. Fork pull requests skip
jobs that check out code and fail the required `CI Success` check and the
additional advisory `Judge gates success` status. A maintainer must
review a fork's code and workflow changes before admitting them onto a
repository branch. Repository Actions settings must require approval for
all outside contributors (`all_external_contributors`): a fork can change
its workflow and remove the YAML admission condition. Approval alone does
not make fork code safe to execute on the persistent runner host.

Runner slots share one host, so jobs can queue behind other workflows.
Report a runner or prerequisite failure to the maintainer with the failing
Actions job URL. Manual live-provider acceptance still needs its GitHub
environment credentials and remote service access.

## Code Standards

- **No defensive programming** against our own code. Access typed fields directly (`obj.field`), not defensively (`getattr(obj, "field", None)`). See [Data Trust and Error Handling](docs/guides/data-trust-and-error-handling.md) for the trust-boundary rationale.
- **Three-tier trust model.** Handle errors differently based on data origin: crash on audit data corruption, quarantine bad user data, validate external API responses at the boundary.
- **No backwards compatibility before 1.0.** 1.0 will carry full backwards
  compatibility. Do not write migration code, dual reads or fallback parsers
  for older versions or formats. State every breaking change, and preserve
  existing preserve/refuse contracts unless a separate change is approved.
  Remove obsolete and commented-out code; this policy alone does not authorize
  migrations, resets or downgrades.
- **Test through production code paths.** Integration tests must use `ExecutionGraph.from_plugin_instances()` and `instantiate_plugins_from_config()`, not manually constructed objects.

## Writing Tests

Use the centralized test factories — do not construct framework objects directly:

```python
# WRONG - couples test to constructor signature
from elspeth.contracts.plugin_context import PluginContext
ctx = PluginContext(landscape=recorder, run_id="run-1", node_id="node-1")

# RIGHT - use factories
from tests.fixtures.landscape import make_recorder_with_run
from tests.fixtures.factories import make_context
setup = make_recorder_with_run()
ctx = make_context(
    landscape=setup.factory.plugin_audit_writer(),
    run_id=setup.run_id,
    coordination_token=setup.coordination_token,
)
```

**Key factories:**

| Factory | Location | Purpose |
|---------|----------|---------|
| `make_recorder_with_run()` | `tests.fixtures.landscape` | Return `RecorderSetup` with a registered run and source node |
| `make_context()` | `tests.fixtures.factories` | Create `PluginContext` with correct wiring |
| `make_landscape_db()` | `tests.fixtures.landscape` | Create in-memory `LandscapeDB` |
| `register_test_node()` | `tests.fixtures.landscape` | Register a node in the audit trail |
| Shared plugins | `tests.fixtures.plugins` | `PassTransform`, `FailingSink`, etc. |

**Additional quality checks:**

```bash
# Tier model enforcement (layer dependency detection)
ELSPETH_JUDGE_METADATA_SIGNATURE_VERIFY_MODE=shape-only-when-key-missing \
  env PYTHONPATH=elspeth-lints/src .venv/bin/python -m elspeth_lints.core.cli check --rules trust_tier.tier_model --root src/elspeth
```

## Whole-tree gates and conventions you will hit

The table in [AGENTS.md § Test Verification Policy](AGENTS.md#test-verification-policy)
maps each kind of change to its gate. Use it to find the gates your change can
reach, then read those gates' sections here before you change a pin.

### Whole-tree gates

The sample connection surface gate under `tests/unit/architecture/` compares shipped connection examples with each registered plugin's admission set and checks that test deployment values remain distinct.

A large share of the test suite asserts over the **entire tree with exact
expected sets**: the set of dynamic-attribute sites, the set of unadjudicated
`getattr` probes, the count of registered plugins, the bytes of a golden file,
the hash of a plugin's source. A change can be locally green, fully typed, and
lint-clean and still fail one of these for everyone on the branch, because the
gate that catches it lives in a test file you did not run.

- The default selection deselects the `testcontainer` marker. If you touched
  schema, SQL, session or Landscape persistence, or a lock, also run
  `pytest tests/ -m testcontainer -n 0` (Docker required; serial because the
  web acceptance fixture shares one PostgreSQL container). CI runs four
  whole-file shards one at a time. All four must pass the required
  `Testcontainer (PostgreSQL contention proofs)` check.
- The default selection also deselects `timing_sensitive`; a green
  `pytest tests/` does NOT cover those tests. Run
  `pytest tests/ -m timing_sensitive -n 0` serially. The required
  `timing-sensitive` CI job also excludes `slow`, `stress`, `performance`,
  `testcontainer` and `live_provider`. These tests assert wall-clock deadlines or
  spawn and kill real processes and can fail under host contention.
- CI runs `trust_boundary.tests` and the plugin `source_file_hash` check.
  The plugin contract hook only runs for changes to its policy or rules.
  Run the CI commands yourself.
- Whole-tree measurements are only evidence when the tree was frozen for the
  duration: on a shared checkout, record `git rev-parse HEAD` and a hash of
  the files you are measuring before and after the run, and discard any run
  where they moved. Prefer a worktree for long runs.
- "Zero findings" from a probe that has never been shown to find anything is
  a failure to look, not a result. Run a positive control alongside every
  negative measurement.
- The wire fidelity matrix
  (`tests/unit/web/composer/test_wire_fidelity_matrix.py`) pins what LiteLLM's
  adapters transmit for the composer's tool lists on each route: whether the
  `function.strict` stamp arrives, and which schema keywords an adapter
  rewrites. A LiteLLM upgrade that turns a row red is fixed by re-measuring
  that route and updating the row with the evidence, never by loosening the
  row. The matrix asserts that LiteLLM loaded its local cost map, which holds
  only because the root `tests/conftest.py` calls
  `configure_litellm_pricing()` before anything imports LiteLLM; a bare
  `import elspeth` does not load it, so keep that call ahead of any import
  that could pull in LiteLLM.

### Gate: attribute contracts (dynamic-attribute sites)

**Pins:** the exact set of `getattr` / `hasattr` / `inspect.getattr_static` /
`__getattr__` sites under `src/elspeth/web/sessions` and
`src/elspeth/web/composer`. Only the ADR-032 LiteLLM admission boundaries (the
`_admit_*` parsers and `_capture_composer_llm_completion_fields`) may use
dynamic attribute access there.

```bash
.venv/bin/python -m pytest tests/unit/web/test_sessions_composer_attribute_contracts.py
```

**Rule.** On a type ELSPETH defines, use direct attribute access; if the
attribute is optional, make it a real field with a default rather than
probing for it. Only when parsing an object ELSPETH does not own is a
sentinel `getattr` legitimate, and that is a Tier-3 admission boundary:
`getattr` with a sentinel, assert the value, construct an owned type, **and**
extend the gate's expected set deliberately in the same change.

**Do not** probe a plugin class with `getattr(cls, "input_schema", None)`:
`BaseTransform.__init_subclass__` moves the class-body declaration into
`cls._declared_input_schema`, so the probe returns a confident wrong answer
for every plugin. Read `_declared_input_schema` and run a positive control.

### Gate: soft-mapping census (contracts)

**Pins:** the per-file, per-form count of every soft mapping annotation in
`src/elspeth` — `dict`/`Mapping`/`MutableMapping` with a `str` key and an
`Any` or `object` value, in every position (all parameter kinds, returns,
and `AnnAssign` at module, class or function scope, wrappers and unions
included), also behind a module-level alias or with `Any`/`object` inside a
wider value type — against `config/cicd/soft-mapping-census.yaml`. It runs inside
`scripts/check_contracts.py`, so the pre-commit `Check Contracts` hook and
CI's `Enforce contract alignment` step both enforce it. The exact counting
rule is `CENSUS_METHOD` in that script and is emitted verbatim into the pin.
Use the same base CI uses for branch pushes.
The contracts check refuses to run without a base choice, and `--no-census-base`
skips the account of open places (for example, with no `origin` remote).

```bash
.venv/bin/python -m scripts.check_contracts --census-base "$(git merge-base HEAD refs/remotes/origin/main)"
.venv/bin/python -m scripts.check_contracts --write-census   # re-pin, in the same commit that moved a site
.venv/bin/python -m pytest tests/unit/scripts/test_check_contracts.py
```

**Rule.** Any drift from the pin fails, in either direction. Adding a soft
site, removing one, or rewriting one form as another all change the counts,
and the re-pin diff is the record of what moved. The burn-down score is the
`soft` total in the pin's `totals` block; it falls only when a site leaves
the soft family — converted to an owned type, or parsed at a
`@trust_boundary` (its `source_param` moves to the `boundary` column, which
counts as a removal). Rewriting `dict[str, Any]` as `Mapping[str, Any]` or
`dict[str, object]` moves a count between columns in the same file and is
not progress; the whitelist-rows-retired figure that credited it is not a
score. Mappings of `JsonValue` have their own column outside `soft`: they are
stricter than `Any` but are not a closed contract.

With `--census-base` the check also accounts for every open place in the `scope`
folders of `config/cicd/soft-mapping-increases.yaml`. An open place is a soft
mapping, a mapping of `JsonValue`, `Any`, `object` or `JsonValue` as data in any
other annotation (`Any | None`, `list[JsonValue]`, a field of type `Any`), a
callable that takes or returns one or takes `...`, a `cast` to one, a `TypeAdapter`
for one, or a class that inherits from one. Every open part of an annotation counts.
An alias counts as what it stands for, and an alias that holds a list or a mapping of
itself is JSON.

Each open place stands on exactly one list, with its live count:

- `owed`: it holds a record of ELSPETH and has no type yet;
- `reasons`: somebody read it, and it stays open for the reason given;
- `unsorted`: nobody has judged it. The file holds only the number per source file.

The output prints the three numbers for each `scope` line. Do not call the owed
number what is left while a place is not sorted. The unsorted number of a file may
only fall. A new place needs a row under `owed` or `reasons`, also when another
place of the file was typed in the same change. A row whose place is gone fails, and
so does a deleted row whose place is still there. An owed place may get a reason
instead of a type; the output names it. A `scope` line cannot be removed while files
under it exist. A place that is gone fails if a new open place with its function and
position appears in a file outside the scope: if it moved, add that file to the scope;
if the two have nothing to do with each other, give the new one another name. If a place
is renamed in the move, only the list of additions shows it, marked `[outside scope]`. `Any`,
`object` and `JsonValue` may not be imported under another name.

A mapping whose keys ELSPETH does not own takes one of the three named types in
`elspeth.contracts.open_mappings`: `PluginOptions`, `JsonSchemaNode` or
`UnparsedObject`. Each has its own column and stays in `soft`. The `open_types`
list in `config/cicd/soft-mapping-increases.yaml` records the exact number of
uses per file and name, anywhere in `src/elspeth`: whose data it is (`data`) and
why its shape is not ours (`reason`). One use more or one fewer fails. Two kinds
of data under one name in a file are two entries. A swap inside one file and
name keeps the count, so a reviewer has to read the diff for it.

A record that ELSPETH writes and reads gets a closed type, also when it comes
back from storage: the step that turns stored bytes into a record may hold an
open object; whatever is passed on after that step is ours. If a new site of that
kind cannot be typed in the same change, it goes to the `owed` list with whose
record it is (`data`), what will type it (`closes_with`) and where it is held
(`sites`). A row is a debt, not a reason. If a place turns out to be open for good,
move its row to `reasons`.

A holder such as `ReceivedToolArguments` says where an open object comes from, not
which keys it has. In the `scope` folders each fixed key read out of `x.value` or
`x.to_wire()`, directly or through one local, is therefore an open place too
(position `read`, form `key read`), counted per function. Handing the whole object
on needs no row. The check does not follow a copy (`dict(x.value)`) or a call.

The check reads annotations by name, so some open types are not counted: a key read by
a method (`x.text("key")`), a model with `extra="allow"`, a `NewType`, the bound or
default of a type parameter, the parameters of a generic alias, open arguments given to
a class over a `ParamSpec` (`Handler[...]`), a star import, and an alias that is not at
module level or is written as text.

Outside the `scope` folders a new soft site shows only in the pinned counts. The
account runs with `--census-base`, so CI applies it and the commit hook does not.

**Re-pin legitimately.** Run `--write-census` and commit the regenerated
file with the change that moved the site. Never hand-edit a count: the
`totals` block is recomputed from the `files` block on every run and a
mismatch is itself a drift. A rebase onto a tip whose census moved needs a
re-pin too; check the diff shows only the sites you expect.

### Gate: masquerade sites (tests included)

**Pins:** every `getattr`, `hasattr` and `getattr_static` probe in the whole
repository — **tests, scripts and skills included** — against the
adjudicated baseline `config/cicd/masquerade_baseline.yaml`. A baseline entry
binds a sorted `probe_shapes` fingerprint for each occurrence, not only a
`(path, qualname, kind)` key and a count, so a one-for-one rewrite of a site
(literal field to reflection, a changed receiver or default, an imported alias
rebinding) fires `probe-shape-drift` even when the key and count are unchanged.

```bash
.venv/bin/python -m pytest tests/unit/elspeth_lints/test_masquerade_gate.py
# after a legitimate change to a probe site:
.venv/bin/python -m elspeth_lints.rules.masquerade.seed_baseline
.venv/bin/python -m elspeth_lints.rules.masquerade.seed_baseline --check   # exits 0 once the reseed is complete
```

**Re-pin legitimately.** Run the seeder and commit the regenerated baseline
in the same change. It preserves an existing classification and
justification only when key, count and shapes all still match, and resets
changed or new subjects to `unadjudicated`, which you then adjudicate with a
reason. Never hand-edit a fingerprint. Removing a baselined site is also a
gate edit: reseed.

**Traps that have fired.**

- Parametrizing a test by attribute *name* and resolving with
  `getattr(module, name)` is a probe. Parametrize with the objects and keep
  readable ids via `pytest.param(..., id="...")`.
- `getattr(obj, "x", None)` "to be safe" on an owned type is the defect the
  gate exists for: the default hides `AttributeError` and lets impostors
  pass. Use direct access. If a test fake then breaks, fix the **fake** to
  model the real contract; never loosen production code to tolerate a fake.
- Passing `getattr`/`hasattr` as a *value* (`wrap(getattr)`,
  `partial(getattr, o)`, `[getattr]`) is inventoried where the carrier is
  called. Aliasing a builtin is not an escape hatch.
- A platform-conditional stdlib constant read with
  `getattr(os, "O_NOFOLLOW", None)` is a masquerade entry and a tier-model
  finding; the honest form is a direct read under `except AttributeError`.
- Never build an unbounded dotted-target string in a loop (`node = node.next`):
  the resolver's loop-head fixpoint terminates only because targets are
  capped at eight segments.

**Do not rewrite the probe resolver.** `elspeth_lints/.../masquerade/inventory.py`
is the single authority; two full replacement attempts were built and rejected
by independent review. The standing stop rules are: no CFG, SSA, history,
replay, lazy-cache or object-emulator growth, and no more than 2.5x runtime
per input doubling. New semantic coverage lands as narrow, ticket-level red
tests against the existing visitor. Corpus agreement cannot validate a
resolver change — the evasion shapes are absent from a tree that passes — so
the oracle is adversarial hand-written cases. `probe_shape` is computed from
the AST node and kind and is invariant under resolver changes; land the digest
comparison as a test before touching resolution.

### Gate: plugin evidence producers

**Pins:** for each file under `src/elspeth/plugins`, how many places hand a
transform result evidence whose size the source does not bound. The engine
enforces the byte limits at run time; this gate stops a new producer from
relying on them. CI runs it with the other audit-evidence rules.

A count shows new places only. It does not show more evidence added at a place
that is already counted, or a dictionary passed to a parse exception that a
counted place later hands over. Test the size of those yourself.

```bash
PYTHONPATH=elspeth-lints/src .venv/bin/python -m elspeth_lints.core.cli check \
  --rules audit_evidence.bounded_transform --root src/elspeth
```

**Obligation.** Write the value out, count it with `len`, or pass it through a
helper from `elspeth.contracts.evidence_excerpt`. When a file's count falls,
lower it in `elspeth-lints/src/elspeth_lints/rules/audit_evidence/bounded_transform/baseline.py`.
Raise a count only for a value that something else bounds, such as a
validated option, and say what in the commit message.

### Gate: trust-tier lint corpus

**Pins:** the finding corpus of the `elspeth-lints` static-analysis rules over
`src/elspeth`. A keyless scan exits 1 with a standing corpus; do not expect
zero. CI does not run this signed check. Operator verification of a reviewed
package is separate from CI.

```bash
ELSPETH_JUDGE_METADATA_SIGNATURE_VERIFY_MODE=shape-only-when-key-missing \
  .venv/bin/python -m elspeth_lints.core.cli check --rules all --root src/elspeth
```

**Obligation.** Capture the corpus before your change, capture it after,
and diff: you must add nothing. Compare finding *sets*, not counts, and
take the baseline after merging the branch you will land on, or sibling work
shows up as your delta. See
[Convention: lints and tier-model tooling](#convention-lints-and-tier-model-tooling)
for the allowlist and signature mechanics.

**Companion CI-only gates.** The boundary-declaration rules run only in CI:

```bash
.venv/bin/python -m elspeth_lints.core.cli check \
  --rules trust_boundary.tests,trust_boundary.scope,trust_boundary.tier --root src/elspeth
```

Run this after any `@trust_boundary` / `@observation_boundary` edit or any
edit to a test one of them references. No pre-commit hook covers it and the
runtime decorator stores `test_fingerprint` without checking it.

### Gate: wire-shape templates

**Pins:** every wrapped-diagnostic producer template in
`src/elspeth/web/composer/no_tool_policy.py`. Templates and
`_split_wrapped_diagnostic` derive from the single
`_wrapped_diagnostic_wire_shape` source and a round-trip test exercises each
one. The round-trip case list is hand-maintained, and
`test_the_round_trip_parametrization_covers_every_wrapped_template`
AST-scans the module and fails when a template has no case.

Rules for a new backend-authored suffix:

- Build it through `_wrapped_diagnostic_template`; never hand-assemble a
  separator, marker, header or footer.
- Add its round-trip case.
- Register it in `_canonical_trusted_suffix_segments` with a matching
  `_split_wrapped_diagnostic` arm. Registration in the `_AugmentationBranch`
  literal governs only the prefix invariant; without the segment registration
  `visible_message_segments` fails closed and publishes your operator notice
  as model prose, silently.
- Exactly one backend suffix per message. Two concatenated suffixes match no
  recognizer arm and demote both disclosures; rebuild from
  `raw_assistant_content` and fold the second fact into the first suffix.

Shared disclosure text (for example the advisor-cohort withheld-prose
disclosure) lives as one constant in that module and is appended to every
message that needs it; never fork a per-message copy.

An END-gate blocked turn publishes the model's reply only with current
publication admission. Otherwise its raw reply is empty and a canonical
withholding notice follows the graph-status notice. The graph-status notices
remain `_PUBLISHED_` forms without a withholding disclosure, as does the
blocker `detail`. The advisor-repair replacer
(`_replace_advisor_repair_public_result`) also withholds model prose.
The two blocked notices it reuses, sign-off pending and
pending handoff, therefore also exist in a withheld form. That form is
defined as the published notice plus the disclosure, so edit the published
one. Only their composers take the required `prose_withheld` flag. A new
blocked notice needs only the published form, unless the replacer will use it
too.

### Gate: declared oracles pin output bytes

**Pins:** content hashes, golden files and byte-exact corpora — the
branch-loss oracles, the DAG scenario corpus, the web catalog knob-schema
goldens under `tests/golden/`, the state-engine proof catalogs. A
behaviour-preserving refactor of a producer can still move pinned bytes.

Grep for hashes and golden files near what you touch, or run the full suite.
When a golden must move, regenerate it with the producer's own tool (each is
named under the gate that owns it) and review the diff: only the bytes your
change explains may move. A frozen oracle under
`tests/fixtures/dag_scenario_corpus/oracle_freeze/` moving means semantics
changed, which is a ruling, not a re-pin. A new corpus case fails the frozen
oracle closed; the fix is a scoped write of that case, never a full
regenerate.

### Gate: plugin inventories, source hashes, scenario-corpus manifest, fingerprint baseline

**Pins:** the exact inventory of builtin plugins and, per plugin, the bytes of
its source. Adding or editing any plugin under `src/elspeth/plugins/` fires
several of these at once, and most have no symptom in the plugin's own suite.

**Source hash.** Every plugin declares `source_file_hash`; the node audit
record carries it, and `docs/architecture/dag/scenario-corpus/v1/manifest.yaml`
pins the audit records literally. Any content edit — even adding a class
attribute — moves it.

```bash
# recompute AFTER `ruff format`; the hash line self-normalises
.venv/bin/python -c "from pathlib import Path; from scripts.cicd.plugin_hash import compute_source_file_hash as h; print(h(Path('src/elspeth/plugins/<kind>/<name>.py')))"
.venv/bin/python -m elspeth_lints.core.cli check --rules plugin_contract.component_type,plugin_contract.plugin_hashes --root src/elspeth
.venv/bin/python -m pytest tests/integration/core/dag tests/unit/architecture
```

Compare strictly (`Cls.source_file_hash == compute_source_file_hash(path)`);
a substring test passes on a comment. `plugin_version` is a static
declaration — do not bump it for a behaviour change. Re-pin in dependency
order: the manifest's literal hash bytes (they appear both plain and
JSON-escaped, so grep the bare hex token), then any
`resumed_full_projection_sha256`, then
`tests/unit/architecture/test_dag_scenario_corpus_contract.py::EXPECTED_CASE_REGISTRY_SHA256`.

**New plugin checklist** (every item is an exact pin):

- `tests/unit/plugins/test_discovery.py` — `EXPECTED_TRANSFORM_COUNT` (and
  the source/sink counterparts).
- `tests/unit/plugins/test_catalog_reference_content.py` — total reference
  count, per-kind `Counter`, `EXPECTED_BUILTIN_IDENTITIES`,
  `DIRECT_CONFIG_REFERENCES`.
- `tests/unit/plugins/transforms/test_external_catalogue_metadata.py` — an
  external-call or non-deterministic transform must appear in
  `EXPECTED_EXTERNAL_TAGS`, `_REQUIRED_GUIDANCE`, and, when it surfaces
  externally controlled text, declare
  `content_trust = ContentTrust.UNTRUSTED`; the catalogue guidance test and
  Composer prompt-shield admission both derive their producer vocabulary from
  that closed declaration.
- `tests/unit/plugins/test_validation_path_agreement.py` — any config with a
  `@model_validator` needs a rejection case in `_TRANSFORM_REJECTION_CASES`.
- `tests/invariants/test_input_schema_config_is_captured.py`
  (`_EXPECTED_MUTATION_REJECTIONS`) and
  `tests/invariants/test_transform_input_contract_is_satisfiable.py`
  (`_EXPECTED_ARMING_REJECTIONS`) — both subset-asserted against the live
  registry; an unlisted rejection hard-fails.
- `tests/unit/web/catalog/test_service.py` — the serialized-summary total
  (a bare `sum(...) == N`) and the knob-schema golden
  `tests/golden/web/catalog/knob_schema/<kind>__<name>.json` (generate via
  `CatalogServiceImpl._schema_cache`).
- `config/cicd/contracts-whitelist.yaml` — entries in both the
  `probe_config:return` block and the constructor block; the constructor
  entry's trailing segment must match the actual `__init__` parameter name.
- `capability_tags`: a tuple of 2–6 lowercase kebab-case tags.
- `PluginAssistance` text is scanned for credential-shaped patterns
  (`token\s*:` trips it); phrase around them.
- The state-engine lifecycle matrix: `scripts/state_engine_plugin_matrix.py`
  (`EXPECTED_COUNTS`, `EXPECTED_VARIANT_COUNT`),
  `tests/golden/state_engine/plugin_lifecycle_matrix.json`,
  `tests/unit/plugins/test_state_engine_plugin_matrix.py`, and the PB-09
  cases in the maintained `docs/architecture/state_engine/proof-catalog/v3`
  (`catalog.json`, `evidence_selectors.json`). The five matrix fields
  are derived field-by-field from the existing corpus, never guessed and
  never clustered. Update the current inventory, PB-09 cases, selectors and
  `CANONICAL_V3_EXECUTION_PROFILES_SHA256`
  (`scripts/state_engine_assessment_lib/common.py`), then
  `tests/unit/architecture/test_state_engine_catalog_contract.py::V3_CATALOG_SHA256`
  **last**. Frozen v1/v2 bytes, vocabulary, profiles and historical pins stay
  unchanged. New profile-case identities require an explicit applicability
  policy for their cells as well as the current support-policy amendment.
- `src/elspeth/web/audit_readiness/boundary_expectations.py`
  (`EXPECTED_TRANSFORM_DETERMINISMS`).
- The frontend plugin-display acronym list lives in
  `src/elspeth/web/frontend/src/components/catalog/pluginDisplayName.ts::ACRONYMS`.
- Pin `source_file_hash` last.

**Fingerprint baseline.** `@trust_boundary` decorators carry a
`test_fingerprint`, the SHA-256 of the AST dump of the test that
`test_ref` names. Editing that test's statements rotates it (comments,
whitespace and `ruff format` do not). Never hand-compute it: write the
decorator without one and paste the value the `trust_boundary.tests` rule
reports. Pinning a widened `suppresses=` is only honest when the named test
asserts the widened arm.

**Plugin discovery inside a worktree reads the main checkout** unless
`PYTHONPATH` points at the worktree (see
[Convention: repository and process hygiene](#convention-repository-and-process-hygiene));
a count that transiently matches a sibling branch's plugin set was never real.

### Gate: no bare TypeError on a plugin process path

**Pins:** that no explicit `raise TypeError` is reachable, uncaught, from a
plugin class's `process` through the class's own code.
For each class under `src/elspeth/plugins` whose `process` is defined in its
own module (on the class or a same-module base), the gate starts at `process`
and follows every reference, called or passed as a callback, to a method of
the class or a same-module base (`self.`/`cls.`/`ClassName.`, and `super().`
into a same-module ancestor), to a method of another class in the same module
(`_Checks.numeric`), to a module-level function of that module, and to every
function a module-level dispatch-table literal holds. A `raise TypeError(...)`,
or a `raise err` after `err = TypeError(...)` in the same function, reached that
way fails unless a `try` on the path catches it without re-raising. The
reviewed expected set is empty.

**Does not see.** A class that inherits `process` from another module is never
a root (7 of the 41 registered transforms: the Bedrock and Azure safety
transforms, Azure AI Search, Azure Content Understanding and Azure Document
Intelligence). The gate does not follow a
composed helper object (`self._builder.build(...)`), anything imported from
another module, or dispatch through a class/instance-attribute table or
`getattr`, and it does not see implicit raises. The RAG query builder's
two `raise TypeError` sites (`transforms/rag/query.py`), which aborted runs
until 11f5475d8 fixed them, were outside its reach at 74c0ce0db. Passing
the gate does not prove a plugin cannot abort the run; the docstring lists
every blind spot.

```bash
.venv/bin/python -m pytest tests/unit/plugins/test_process_path_type_error_gate.py -n 0
```

**Why.** A bare `TypeError` matches no conversion in the engine, so it aborts
the run instead of routing the row; twelve batch plugins copied that
convention for wrongly-typed row values from one another (elspeth-5887fb7928).
A wrongly-typed row value returns `TransformResult.error(...)` naming the field,
the expected and found type and the row index, never the value; in a batch
helper that returns a value, raise `BatchRowTypeError`
(`plugins/transforms/_batch_row_types.py`) and convert it once in `process()`.

**Escape hatch.** When a `TypeError`'s condition genuinely reads no row value,
prefer raising a Tier-1 exception class. Otherwise add a reviewed entry to
`REVIEWED_PROCESS_PATH_TYPE_ERRORS` in the gate file in the same change, with
a comment saying why. The key is `<path>::<function>::TypeError`, never a
line, and each key admits one site. There is no inline suppression. The gate
also asserts it rooted at no fewer than `MIN_PROCESS_ROOTS` process methods,
because a scan that stopped seeing the plugin tree reports the same empty set
a clean tree does.

### Gate: template renderers and the Tier-1 process-boundary latch

**Pins:** which code can render a row through Jinja. Over every gate-visible
file under `src/elspeth`, `tests/unit/plugins/infrastructure/test_template_call_sites.py`
asserts the exact sets of (a) modules importing a Jinja environment or
`Template` class (the template infrastructure, `core/templates.py`, which only
parses, and the S3 key template); (b) `SandboxedTemplate(...)` construction
sites (the LLM and RAG renderers, and RAG's config-time compile); and (c)
`create_sandboxed_environment()` calls without `value_free=True`, per file,
with every `render`/`generate`/`stream` call in those files passing only
`run_id`/`timestamp`.

```bash
.venv/bin/python -m pytest tests/unit/plugins/infrastructure/test_template_call_sites.py -n 0
.venv/bin/python -m pytest "tests/unit/engine/test_executors.py::TestReRaiseGuardPattern" -n 0
```

**Why.** Only `SandboxedTemplate` withholds a row value from a render failure;
Jinja's and Python's own messages quote it. A new renderer is a new place a row
value can reach an audit reason, so it is judged, not inherited. Render a row
through `SandboxedTemplate`; a path or key template that renders run-level
names only may use `create_sandboxed_environment()` and must be added to the
expected set in the same change.

**The latch.** `TestReRaiseGuardPattern` refuses an `except TIER_1_ERRORS`
handler that returns. The template render worker is a spawned child, which
cannot raise into the parent, and an exception escaping it is printed to the
inherited stderr. So its render arm replies `render_tier1` with the class name
and the parent raises `FrameworkBugError`. That handler is exempt through
`_PROCESS_BOUNDARY_LATCHES`, keyed by `(path, enclosing function)`, never
through the file-name `_HANDLER_ALLOWLIST`. An entry that no longer matches a
handler fails the gate.

### Gate: runtime-rejection parity

**Pins:** every `raise` under `src/elspeth/core/dag/` and
`src/elspeth/core/config.py`, plus every declarative pydantic `Field(...)`
constraint on those settings models, against a reviewed disposition in
`config/cicd/runtime_rejection_parity.yaml` (`mirrored` with a Stage-1
`error_code` or `fn:<validator>` counterpart, `abstains`, `structural`,
`not_authorable`, or `unmirrored` under a ratchet ceiling).

```bash
.venv/bin/python -m pytest tests/unit/scripts/cicd/test_runtime_rejection_parity_gate.py
.venv/bin/python scripts/cicd/runtime_rejection_parity.py --write   # seeds the new entry; adjudicate it
```

Adding a runtime rule without an authoring-time counterpart is exactly what
the gate exists to catch. Rewording a message re-keys the site; carry the
adjudication across. Never hand-edit a `key`. Stage 1 mirrors the runtime
name and label rules by calling the runtime's own validators, so test fixture
node ids and labels must be runtime-valid — fix the fixture, never relax the
mirror.

### Gate: scoped Literal copies

`tests/unit/architecture/test_scoped_literal_copy_gate.py` parses
`src/elspeth/web/composer`, `src/elspeth/web/sessions`, `src/elspeth/contracts`,
`src/elspeth/composer_mcp`, and `scripts/cicd` without importing the scanned
modules. It flags exact string sets, lists, tuples, and dict-key sets that
repeat a string `Literal` or enum declared in those paths and owned by the
same module or imported by name. It follows composed `Literal` definitions
when every part resolves to strings through nested `Literal` expressions or
by name, preferring a same-file definition over a uniquely defined imported
one. Inline `Literal[...]` annotations that restate an owner are not copies.
Use `literal_values` or enum iteration for membership. For an independently
authored total mapping, pin its keys to the live owner in a two-sided test
that fails for both missing and extra keys. Name that test in the baseline
for a retained mapping and remove stale rows when a copy goes away. The gate
does not catch subsets, single-member collections, owners neither local
nor imported, copies that have already drifted, or non-string members.

### Gate: Landscape mutation fencing

**Pins:** in `tests/unit/architecture/test_web_landscape_mutation_fencing.py`,
four frozen inventory pins — production callers, coordination callers,
internal facade edges, subordinate `Connection`-helper edges — plus a
canonical DML digest (`_EXPECTED_DML_INVENTORY_SHA256`) over every current
mutation construction. Five violation sets ride the same file: caller
authority, coordination caller authority, API authority, transaction order,
and escapes.

Violations and inventory drift both fail the gate. A pin is a defect detector, and drift in
one means something moved that nobody accounted for. An inventory test can
stop at the first failing check. Use the maintainer tool to score the
inventories and five violation sets together:

```bash
.venv/bin/python scripts/fencing_inventory.py .                    # inventories and violation sets
.venv/bin/python scripts/fencing_inventory.py . --baseline <tree>  # unchanged / arrived / departed / moved
```

An arrived row is re-derived, a departed row is a code change to read, and a
moved fingerprint is a call whose arguments changed.

### Gate: Web reserve proof

**Pins:** digests of the reviewed method bodies in `tests/helpers/web_reserve_*.py`,
and, for the same methods, a readable outline in
`tests/helpers/web_reserve_reviewed_outlines.py`: the guards, writes and exits
that must keep their content and order. A digest records that a body was
reviewed; the outline still refuses after the digest is updated.

When a reviewed method changes, read the change first, then update every
digest that binds it. If the outline also fails, a guard, write or exit moved:
change the outline only when that move is intended, and keep a mutation for the
method in `tests/unit/architecture/test_web_reserve_reviewed_outlines.py`.

### Gate: Sessions database mutation authority

**Pins:** the reviewed production writer manifest for the Sessions database
in `tests/unit/architecture/test_session_db_mutation_authority.py`, plus the
exact table policy. Writer identities are AST fingerprints with occurrence
ordinals, so replacing, duplicating or removing a site cannot be hidden by an
unchanged count, and the manifest enumerates through `iter_gate_files` from
`tests/helpers/tree_gate.py` like every other whole-tree gate.

The manifest is fail-closed: a direct production writer is not admitted until
it is routed through a named typed authority. Adding a write to a Sessions
table means binding it to that authority and re-deriving the manifest entry —
never widening the policy to accept the raw site.

### Gate: CSS barrel structure

**Pins:** every custom property referenced with `var()` in the frontend is
defined in a stylesheet — an inline React style does not satisfy the
whole-tree token gate — and the `@media (forced-colors: active)` corpus in
`src/elspeth/web/frontend/src/styles/themes.css` is a single canonical final
block. Do not add a standalone forced-colors block before it: the contrast
gate treats the first block as canonical and inspects only that partial
corpus. Run the frontend suite (`npm --prefix src/elspeth/web/frontend test`)
after any stylesheet change.

### Gate: Playwright auth state

Playwright's global setup rewrites the shared
`src/elspeth/web/frontend/tests/e2e/.auth/user.json` for the whole worktree.
The path is resolved from the config file's own directory, not the repo root.
Distinct backend and frontend ports do not isolate it, so two concurrent
Playwright runs in one worktree corrupt each other's authenticated state. Run
every Playwright suite sequentially per worktree.

### Gate: no test module loaded as a pytest plugin

**Pins:** that no module under `tests/` (conftests included) names, in
`pytest_plugins`, a module whose last dotted component starts with `test_` or
ends with `_test`.
`tests/unit/architecture/test_pytest_plugin_targets.py` enumerates through
`iter_gate_sources` and reads the AST, never the text. Those two leaf shapes
are pytest's default `python_files` (`test_*.py` and `*_test.py`), so the
gate also fails if the configuration ever sets `python_files` to other
patterns; update its leaf rule to match them.

```bash
.venv/bin/python -m pytest tests/unit/architecture/test_pytest_plugin_targets.py
```

**Why.** A fixture borrowed from a test module this way resolves by
accident. Inside a package, pytest registers a module's fixtures once: if the
provider file is collected before its consumer, the fixtures stay scoped to
the provider and the consumer fails with `fixture '...' not found`. Outside a
package, the provider is imported under two module names, each with its own
module state, and adding an `__init__.py` breaks every consumer. Sorted
collection order hid both.

**What it accepts.** The gate fails closed on anything it cannot read
statically. It accepts only a module-level plain assignment (`=` with one
target, or an annotated assignment with a value) of a literal: a string,
which the gate splits on commas exactly as pytest does, or a list or tuple of
strings, whose elements pytest does not split. Every other place the name is
spelled as a variable, an attribute, an import, a keyword, or the name of a
`def`, `class`, `except` capture or `match` capture is a finding at its file
and line: an assignment inside a function, class or
`if`/`try` block, `+=`, `.append`/`.extend`/`.insert` or any other method
call, an item write, `del`, destructuring, a chained assignment
(`alias = pytest_plugins = []` would let `alias.append` change the list), a
walrus, an annotation without a value, a read
of the name (so an alias cannot be mutated later), an import of it, a `def`
or `class` of that name, and an attribute named `pytest_plugins` on any
object. The gate also fails when its walk did
not reach its own file or found no declaration at all, so a wrong root cannot
pass it vacuously; it does not pin which declarations exist.

**Limits.** It does not see a write that never spells the name
(`globals()` or `vars()` item writes, `setattr`, `exec`), a star import of a
module that declares it, a module `__getattr__`, plugins named outside
`tests/` (`-p` options, `PYTEST_PLUGINS`), or a fixture module that itself
imports from a test module: only the named module's last component is
checked. Nor does it report a spelling that cannot bind the module's name: a
function or lambda parameter, a type parameter, a bare `global` or `nonlocal`
(a write after it is a finding), or the module in `from pytest_plugins import x`.

**Fixing a red.** Move the shared fixture, and every helper it needs, into a
module under `tests/fixtures/` or the nearest common `conftest.py`. Bind it in
each user by assignment (`operation_store = composer_operation_store.operation_store`);
pytest discovers that module attribute as the user's own fixture. Do not use
`from ... import operation_store`: ruff reports F401 and F811 where a test
takes the fixture as an argument. A `tests/fixtures/` module may still be
listed in `pytest_plugins` when its fixtures are meant to be global.

### Gate walker and scratch directory

**Pins:** that every whole-tree gate enumerates files through one authority.
`tests/unit/elspeth_lints/test_python_file_walker_authority.py` fails on any
literal `rglob("*.py")` or `os.walk(` under `tests/` — in docstrings and
comments too.

- Enumerate with `iter_gate_files(root)` / `iter_gate_sources(root)` from
  `tests/helpers/tree_gate.py`. They derive from the lints exclusion authority
  (`elspeth_lints.core.ast_walker.iter_python_files`), subtract everything git
  ignores so a local gate measures exactly the tree CI measures, and raise a
  named `TreeNotFrozenError` (a file vanished mid-walk: the run is void) or
  `GateSourceError` (unreadable or unparseable) instead of skipping. A walk
  that is genuinely not a Python-file walk goes in that test's
  `_NOT_PYTHON_FILE_WALKS` allowlist with a reason.
- Scratch reproduction tests live in `tests/_scratch/` and nowhere else. It is
  gitignored, pytest still collects it, and no gate can see it. A scratch file
  anywhere else under `tests/` is a gate input from the moment it exists, and
  deleting it during another run crashes that run.
- `.pre-commit-config.yaml`'s lint hooks are pinned by
  `tests/unit/elspeth_lints/test_pre_commit_triggers.py`. For incremental
  rules, `tests/unit/elspeth_lints/test_core_smoke.py` requires
  `--fail-on-inert` on policy checks and forbids it with `--files`.

### Convention: trust-tier rules

The three-tier model in
[Data Trust and Error Handling](docs/guides/data-trust-and-error-handling.md)
is enforced by the `trust_tier.*` lint rules. The rules a contributor meets
most:

- **Tier 1 (our own audit data and owned types):** access directly and crash
  on violation. No `getattr`/`hasattr` defaults, no broad `except` that
  swallows, no defensive `isinstance` on a type we construct ourselves. A
  Tier-1 nominal invariant must raise; do not soften it to a warning.
- **Tier 2 (user data):** quarantine the row, never the run. A transform that
  cannot produce a row returns `TransformResult.error(...)` so the row leaves
  through `on_error` (at a batch node the whole batch fails); a caught
  exception's tier is the discriminator, and the cheapest way to say so is a
  narrowed parameter type. A wrongly-typed row value is rejected the same way,
  never coerced and never raised on — see
  [Gate: no bare TypeError on a plugin process path](#gate-no-bare-typeerror-on-a-plugin-process-path).
- **Tier 3 (external input):** parse at one declared boundary and construct an
  owned type. Read foreign data through a single named accessor per module
  (for example `_node_str_option(node, key)` in `interpretation_state.py`,
  `finish_reason_from_raw_response` for SDK responses) rather than scattered
  `.get()` reads.

**Declaring a boundary.** `@trust_boundary(source_param=..., suppresses=(...),
invariant=..., test_ref=..., test_fingerprint=...)` marks a Tier-3 parser;
`@observation_boundary` is the form for a pure projector that returns a
sentinel instead of raising and takes no test reference. What the lint's
suppression walk actually follows, measured:

- A boundary can only ever suppress **R1 and R5** (`contracts/trust_boundary.py`
  declares `BoundaryRule = Literal["R1", "R5"]`). R2 (`getattr` default), R4
  (broad handler), R6 (silent handler), R7, R8 and R9 findings need a real
  code change or a written rationale.
- The trail is kept through subscripts, attributes, `.get()`, iteration,
  unpacking, walrus, branched assignment, comprehension generators, `list()`
  or `cast()` wrapping on the right-hand side of an assignment, and a helper's
  *return value* (`x = helper(param)`).
- The trail is lost for a name bound inside a `try:` body and read **after**
  the try (whether the handler raises, returns, or reassigns), for nested
  `def`/closure bodies, for `zip(...)`/`enumerate(...)` loop targets, and for
  `cast(T, derived[k]).get(...)` in receiver position. The house shape is one
  `try:` around the whole parse, `raise ValueError` inside it, and one
  `except` that converts to the domain error. Do not rewrite loops into index
  arithmetic or drop `strict=True` to regain suppression; rationalise instead.
- Every decorator argument must be a literal (a non-literal voids that
  decorator with `R_TB_NONLITERAL`), `@classmethod` must be outermost, and a
  `test_ref` must resolve to a test whose own body holds the `pytest.raises`,
  calls the decorated function through `source_param`, and names an exception
  the `invariant` prose also names — the rule reads exception names out of the
  prose with an `*Error|*Exception|*Warning` suffix regex.
- Decide suppressibility by running the rule: the non-failing
  `R_TB_SUPPRESSED` observation stream names every site a decorator covers.
  Do not reason from the decorator, and re-verify any "not a boundary
  because X" comment before honouring it.
- Narrowing a broad `except` converts an R4 into an R6 at the same line;
  only a `raise` (or an explicit routed error result) clears it. Recording a
  constructed error record into a validator accumulator is explicit;
  `errors.append(str(exc))` is not. `raise X from None` inside a handler is
  not context-free.

**Exact-type idiom.** The house form for an owned-type check is
`type(x) is C`, but it is not a drop-in for `isinstance`: it gives mypy no
negative-branch narrowing on a union (check `reveal_type` on the else arm), it
is unconditionally false for `Enum` and for any subclass a test double
introduces, and every nested mapping reached through a `deep_freeze`d options
bag or `ToolResult.data` is a `mappingproxy`, so `type(x) is dict` there is
always false. Polarity decides how bad that is: a check that gates a control
block fails open. Keep `isinstance` where the negative arm or a subclass
matters, and say why in the rationale.

**Never shape code around the lint.** An honest fix is always preferred to
minimising allowlist or signature churn; re-signing is the operator's lowest
priority. Do not add aliases, padding, reordering, or dead code to preserve a
fingerprint, and never hand-edit a `judge_metadata_signature` or a
`test_fingerprint`.

### Convention: validate by trust domain

[ADR-032](docs/architecture/adr/032-validate-by-trust-domain.md): nominally
type what ELSPETH owns, parse what it does not.

- For an owned type, `isinstance` against the concrete class we define (or the
  exact-type form above). Plugin config unions use nominal admission of the
  `Base*` category plus owned MRO evidence
  (`declares_discriminated_config_variants()`), not capability probes.
- For a foreign object, sentinel `getattr` plus value assertions, then
  construct an owned type at the boundary.
- Never use a `runtime_checkable` Protocol as a security or dispatch control.
  It is structural, so an impostor passes; widening it silently reclassifies
  every implementation tree-wide; and since Python 3.12 it rejects
  dynamic-attribute objects such as pydantic `extra="allow"` models. Engine
  dispatch is nominal.
- pydantic passes a nested mapping through by identity even under
  `strict=True`, so a `dict[str, Any]` request field is not proof that its
  inner values are exact dicts. Dispatch on a discriminated union's own tag
  where one exists.
- An exact key-set assertion (`if set(item) != expected: raise`) guarantees
  the expected keys are present. Values can still be `None`. Use subscripts
  after it, and prefer `_exact_mapping`-style helpers that check and
  return in one step.
- Use `is_normalized_field_name(x)` to check whether a header is already
  normalised and `is_valid_field_name(x)` to validate an identifier.
  A config-time name comparison compares canonical row keys, not config literals.

### Convention: composer invariants

The two non-negotiable rules — **the LLM does the job; no composer path
bypasses the provider** and **there are no tutorial-special paths** — are
stated in [AGENTS.md](AGENTS.md#composer-invariants-non-negotiable) and
[ADR-031](docs/architecture/adr/031-tutorial-is-a-fixed-script-canary.md).
Working rules that follow from them:

- A new node kind or behaviour arm is a **parity sweep** across every
  `node_type` dispatch site: the binder, proposal projection and
  `validate_payload`, wire cardinality, the frontend union / decoder /
  renderers, and the teaching skills. Never a lane-scoped schema narrowing.
- The composer authors both `coalesce` and `row_union` (a plugin-free
  `require_all` N-to-N barrier), and a `row_union`-bound fork inside any
  bound region is a build-time rejection.
- Scalar routing fields are the runtime authority; sink-targeting edges are
  their mirror and must agree. One predicate, `edge_lowering_error` in
  `web/composer/state.py`, decides legality for both `upsert_edge` and
  Stage-1 `validate()`; extend its matrix and its pin
  (`test_edge_route_reconciliation.py`) together, and reconcile the mirror
  through the existing `_apply_sink_edge_route` /
  `_reconcile_node_sink_mirror_edges` helpers, never by hand in a new tool.
- "Validated" is reserved for a green Stage-2 preflight. A skipped ledger row
  is not a verdict: `_skipped_checks` emits every check downstream of a halted
  stage as `passed=False` with `outcome_code=CHECK_OUTCOME_SKIPPED_AFTER_FAILURE`,
  so discriminate on `outcome_code` (or dispatch through
  `execution/completion_gates.advisor_signoff_check_failed`) rather than
  reading `passed` alone.
- Every advisor-cohort terminal publication is attributed through
  `record_advisor_terminal_publication`; adding a publication branch adds its
  literal and its emit.

### Convention: passes_through_input presence discipline

`passes_through_input` and `forwards_input_fields` are **presence** promises:
the field survives the transform. They say nothing about its value; the value
promises are `preserves_input_values` (transform) and `observed_value_type`
(source), and a presence flag never implies a value promise.

- Every test fake that models a plugin protocol must carry all of these
  attributes truthfully. The graph builder reads them directly, so a missing
  one is an `AttributeError` at build (or a silent structural-conformance
  failure at an `isinstance` site). Add the attribute to the fake; never
  weaken the builder's read. Grep for fakes that assign the flags in
  `__init__` as well as in the class body.
- The field-collision gates are capability-keyed: they arm only when
  `can_overwrite_input_fields(passes_through_input=, forwards_input_fields=)`
  (`contracts/field_collision.py`) is true. A fake that declares colliding
  output fields without the presence flags disarms the gate and goes green
  for the wrong reason. The capability is instance-level on `field_mapper`
  and the explode transforms; the class attribute is not evidence.
- `declared_output_fields` is an honest guarantee claim, never narrowed to
  keep a gate asleep. A reductive transform's output `SchemaConfig` must not
  carry the authored input `fields`.
- A `*_field` option with a non-`None` default leaks its column name into
  `consumed_input_fields` on every arm. Default such options to `None`,
  expose `read_<opt>` for the effective spelling and `named_<opt>` for the
  arm-aware declaration, and feed the latter through `declared_input_fields`.
  A str-defaulted `*_field` option is a required input.
- Forwarding transforms declare the extras they forward; the extras firewall
  walk is separate from the presence walk.
- **Zero rows is a fail state.** A transform that yields no row returns
  `TransformResult.error(..., retryable=False)`. An empty *value* (`,,,`, an
  empty line) is a row and is emitted. `can_drop_rows = True` with
  `TransformResult.success_empty()` is the only legal zero-emission shape and
  exists for genuine filters and bound-group openers, not for an expander
  handed an empty container.

### Convention: test discipline (fakes, mocks, fixtures)

- Use the factories in `tests/fixtures/` (see [Writing Tests](#writing-tests))
  and test through production code paths.
- A fake models the real contract. When production code and a fake disagree,
  fix the fake. A fixture that hand-builds a producer's output must match the
  shape the producer actually emits (for example a `ValidationResult` with
  the skipped tail); a shape no producer emits lets every test agree with a
  projection that never fires. Where possible build the fixture by calling
  the producer.
- `tests/unit/test_mock_discipline_baseline.py` pins unspecced mocks
  tree-wide. Give every `Mock` a `spec`, and put a fake's attributes on the
  fake rather than relaxing production reads.
- Declaration tests pin *existence*, not truth: a test that asserts a finding
  set (`Counter`) turns red when a finding is honestly removed — update the
  pin, do not keep the finding.
- Fixture names must be runtime-valid. Processing node names start with a
  letter. Sink names are lowercase and can also start with a digit or an
  underscore. Both have a 38-character limit. Connection names allow 64.
  Avoid reserved names (`fork`/`continue`/`on_success`) and the `__` prefix. A
  fixture with `on_validation_failure="quarantine"` must declare the
  quarantine sink.
- The `tests/unit/docs` suite pins wording in public documents (SECURITY,
  CONTRIBUTING, README); check it after a docs edit.

### Convention: audit and lineage recording

- Trust tier belongs to the row and is set at the source; downstream code
  reads it, never re-derives it.
- Batched rows are first-class ([ADR-020](docs/architecture/adr/020-retire-batch-llm-transforms.md)):
  every row leaves in good order or quarantines, and aggregation members'
  buffered acceptances keep the original `batch_id` across crash-retry.
- Group-loss reasons are categorical tokens recorded through
  `record_group_loss`, which is idempotent on
  `(run_id, closer_name, group_id, member_key)`. They come from the closed
  `GroupSettlementReason` `StrEnum`
  ([ADR-042](docs/architecture/adr/042-group-settlement-observability.md))
  for coalesce and scope/collector closers, and from row_union's sibling
  vocabulary in `engine/row_union_executor.py`, which stays outside that enum
  by ruling. Merged-versus-failed is discriminated by release status, not
  completion. A new producer reuses one of those vocabularies rather than
  inventing prose.
- The loss seam is not single: coalesce branch loss, empty-group records
  (`record_empty_expansion`, gated on `creates_tokens`) and contract
  violations are separate ledgers with separate consumers.
- LLM messages are `Sequence[ChatMessage]`; `wire_messages` and
  `audit_messages` are the only two exits, and image bytes never reach audit,
  tracing, logs or exception text. Value-source findings are response and
  log egress.

### Convention: web composer and frontend

- Secret wiring is deny-by-default. `WebSettings.secret_wiring_allowlist`
  authorizes only exact `(secret, component_type, plugin, option_key)` matches.
  The component vocabulary is `source|transform|sink`, with aggregation and
  collector nodes represented by `transform`. Preserve all three enforcement
  seams: `wire_secret_ref` checks before mutation;
  `validate_secret_evidence` rechecks every authored marker so patch, YAML, and
  other marker entry paths cannot bypass the policy; and `/execute` requires a
  state-bound, out-of-band 428 acknowledgement before run creation and fanout.
  LLM and composer-tool arguments never grant execution approval, while
  credentials lowered from server-authored operator profiles remain exempt.
- When adding a field to `SourceSpec`/`NodeSpec`/`OutputSpec`, check the
  `canonical-field-inventory` table in
  `src/elspeth/web/composer/skills/pipeline_capabilities.md` and the frontend
  API contracts that consume the spec fields. For composer tool arguments,
  check the redaction snapshot
  (`.venv/bin/python scripts/cicd/bootstrap_redaction_snapshot.py --write`). Only
  hashes may move, never `sensitive_path_count`, unless a sensitive path was
  intended.
  Serialise
  optional spec fields as omitted-when-`None` so persisted
  `composition_content_hash` values stay byte-identical.
- The CSS barrel rules are under
  [Gate: CSS barrel structure](#gate-css-barrel-structure).

### Convention: lints and tier-model tooling

- Run the gate with an explicit `--rules` selection and `--root src/elspeth`;
  a bare `check` exits 2. The
  `ELSPETH_JUDGE_METADATA_SIGNATURE_VERIFY_MODE=shape-only-when-key-missing`
  prefix lets a contributor without the operator key run it; shape-only
  verification cannot detect forged judge metadata. CI never receives the
  operator key and does not claim signed allowlist clearance. An
  operator-controlled context must verify the exact reviewed candidate with
  trusted verifier code before claiming that clearance.
- The `trust_tier.tier_model` allowlist under `config/cicd/enforce_tier_model/*.yaml`
  seals each judged suppression with an operator-held HMAC signature. A
  v2 exact match checks both `ast_path` and `scope_fingerprint`. A relocated
  site can still match if its enclosing scope fingerprint and position
  within that scope are unchanged. Judge coverage by running the real allowlist and diffing
  against an allowlist-disabled run, never by comparing keys. Per-file
  `pattern:`/`max_hits:` ratchet blocks suppress without a ruling; driving a
  pattern to zero fails the gate with `Unused tier-model per-file rule`, so
  lower the ceiling in the same change.
- A keyless run in shape-only mode still applies matching suppressions.
  If the right code change removes a finding at
  a signed site, make it; the entry becomes `stale_delete` and the operator
  re-signs once. Do not write a rationale that restates a still-binding
  ruling for code you did not change. Contributors never hold the signing
  key, never hand-edit a signature, and stage signing work through the
  `elspeth-judge` workflow described in AGENTS.md.
- `fp=` includes the rule, module-rooted AST path and node dump.
  `scope_fingerprint` covers the enclosing scope.
  A docstring added to the signed function shifts every
  `body[N]` index in it.
- The R5 exemption map `_R5_NAMED_BOUNDARY_CONTEXTS` is measured: every entry
  must resolve to exactly one live definition, and a moved function is not
  successor-included. `TierModelVisitor` is path-sensitive; computing a
  justify key by hand with the wrong relative path invents findings.
- Allowlist YAML enumeration is one non-recursive authority
  (`allowlist.iter_allowlist_yaml_paths`) that refuses nested documents.
  When checking source bindings, the loader warns and skips a judged entry
  for a deleted source file.
- The pre-commit mypy hook receives changed Python files under `src/elspeth/`
  and `elspeth-lints/src/`. A module others import through must re-export
  with the `X as X` form.

### Convention: repository and process hygiene

- The pre-commit secret scanner rescans every line of a touched file. Append
  `# secret-scan: allow-this-line` to a false positive. Bypass hooks with
  `--no-verify` only with the maintainer's explicit permission for that
  commit. A failed hook leaves files staged.
- Worktrees symlink `.venv` to the main checkout. A bare `uv pip install`
  inside one clobbers the main venv, and a bare `python`/`pytest` inside one
  imports the **main** checkout's `elspeth`. Run
  `PYTHONPATH=<worktree>/src:<worktree>/elspeth-lints/src <venv>/bin/python -m pytest ...`
  and verify both `elspeth.__file__` and `elspeth_lints.__file__` before
  trusting a result; `elspeth_lints` lives in a separate source root.
- Do not use `git stash`; use a worktree or a commit. The agents' Bash guard
  refuses it (except `list` and `show`) in the main checkout; elsewhere, and
  for commands typed by hand, it is a convention that no git hook enforces.
  (The old `.git/hooks/pre-stash` never
  ran: git has no `pre-stash` hook. Removed 2026-09-02.)
- Whole-tree gates differ in whether they scan `.agents/skills/**/*.py`.
  The `--root src/elspeth` tier gate excludes it. Ruff `T20` is ignored
  there, as under `scripts/`. `.claude/skills/` holds compatibility symlinks
  into that tree which the gate walker does not follow: it carries the same
  `T20` ignore so a resolved path is treated alike.
- When you add a whole-tree gate or standing convention, document the rule
  here in the same commit.

## Commit Guidelines

- Keep commits focused on a single logical change.
- Write commit messages that explain *why*, not just *what*.
- Before committing, run the checks your change can reach and let the
  pre-commit hooks pass; the full suite runs on the release branch before a
  release (see "Running Quality Checks").

## Reporting Issues

Open an issue on GitHub with:

- A clear description of the problem or suggestion.
- Steps to reproduce (for bugs).
- Expected vs. actual behavior.

For security-sensitive issues, follow [SECURITY.md](SECURITY.md) instead of
opening a public issue with details. Do not include exploit details, secrets, personal data, or sensitive audit material in a public issue.

## License

By contributing, you agree that your contributions will be licensed under the [MIT License](LICENSE).
