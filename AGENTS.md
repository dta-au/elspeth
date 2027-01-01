# ELSPETH — Agent Guide

ELSPETH (Extensible Layered System for Processing, Evaluation, Transformation
and Handling) is a pipeline engine for building, validating, running, and auditing
LLM/data workflows whose outputs must be reviewed, explained, and reproduced.
Two authoring surfaces — version-controlled YAML and the authenticated Web
Composer (an LLM tool loop) — target one runtime model: the same plugin
contracts, graph validation, executor, Landscape audit trail, and run
accounting. Validation and audit are part of the workflow, not after-the-fact
diagnostics.

This file is the harness-neutral covenant for any agent or contributor. The
maintainer's own agent toolchain (issue tracker, code map, delegation
conventions) is described in [docs/maintainer/toolchain.md](docs/maintainer/toolchain.md);
none of it is required to contribute.

# Operating Model

Infer the task and its scope from the instructions and the conversation, and
proceed without asking on reversible steps: creating a worktree, resolving a
merge conflict, read-only checks. Ask before anything destructive or
irreversible. A draft PR is fine for a contributor's own branch. In the
maintainer's own workflow only the branch lead opens PRs: the release PR to
`main`
([docs/maintainer/integration-book.md](docs/maintainer/integration-book.md)).

Do all project work inside the project root or a worktree, never in `/tmp`.
Temporary files (`TMPDIR`, pytest `--basetemp`) are not project work: put them
on disk outside `/tmp`, under `~/.pt/<session>/<lane>`, and delete a run's
basetemp when it exits 0.

## Public repo hygiene

This is a public repository. Never write security weaknesses, bypass methods
or protection gaps into commit messages, scope docs, PR text or branch names.
Describe the fix in neutral terms and keep exploit details in private channels
only.

## Working Directory Discipline

- The Bash tool persists its working directory across calls. Begin any script,
  test, or build invocation with an explicit `cd <repo-root> &&` rather than
  assuming the current directory.
- When operating in a worktree, state the worktree path in the command; never
  rely on an earlier `cd`.

## Claims Must Be Measured

- Counts, inventories, and parity checks must come from the live source of
  truth (registry, DB query, API), never from a regex over source files.
- After any status claim ("fix landed", "ticket closed", "branch merged"),
  re-verify against the current HEAD before writing it into a checkpoint or
  handoff doc.
- State no conclusion by inference — coverage gap, branch landed, root cause,
  file size, row count. Run the measuring command first and show its raw
  output beside the claim.
- Control an ad-hoc instrument before you trust a number it produced: run it
  against a known-positive case it must match and a known-negative case it
  must not. A `grep`, `find -size`, glob or regex that silently matches
  nothing returns exactly what a correct one returns when there is nothing
  to find, so a clean answer is not evidence the instrument works.
- A positive assertion over a filtered subset is still a negative claim, and
  a partial capture (`.*?` under `re.S`, `git rev-parse` echoing a missing
  path back) fails toward passing. When an instrument decides a gate, mutate
  the thing it should catch and confirm it goes red.

## Quick reference

```bash
source .venv/bin/activate      # uv-managed venv (Python 3.14)
pytest tests/                  # CI splits this selection between Test shards and Landscape long-run proofs. Excludes slow, stress, performance, live_provider, testcontainer and timing_sensitive
pytest tests/ -m testcontainer -n 0   # Full local selection (Docker, serial). CI runs four whole-file shards.
pytest tests/ -m timing_sensitive -n 0   # all timing-sensitive tests, serial (CI exclusions below)
pytest tests/path::test -n 0   # ONE test: -n 0 disables the default 12 workers (needed for pdb / -s)
ELSPETH_JUDGE_METADATA_SIGNATURE_VERIFY_MODE=shape-only-when-key-missing \
  elspeth-lints check --rules all --root src/elspeth   # keyless operator trust-tier diagnostic
elspeth run --settings examples/<name>/settings.yaml --execute
```

### Canonical scripts: worktree cleanup, branch safety, full-suite gate, examples gate

Four scripts under `scripts/` are the canonical way to do the tasks agents
otherwise improvise by hand. The branch check runs immediately and is
read-only by default. The other three preview their actions without `--execute`. Each
script's header documents its flags, classifications, exit codes and the
reasons behind its safety rules: read it before the first use. Prefer them over
retyping the underlying git and pytest incantations, and fix the script when a
rule is wrong rather than working around it.

- `scripts/worktree-cleanup.sh` removes only clean worktrees whose HEAD has
  landed (plus verified SUPERSEDED ones) and never forces a present tree.
  `--link-venv` only repairs a missing `.venv` symlink and removes nothing;
  `--link-node-modules` links the frontend's `node_modules` from the main
  checkout and refuses when the `package-lock.json` files differ.
- `scripts/branch-safety-check.sh` is the read-only pre-flight before a commit,
  rebase, merge or push. It uses **named two-dot** ranges for the base
  and a three-dot symmetric difference for the upstream.
  Exit 1 on any FAIL.
- `scripts/full-suite-gate.sh` runs the local release checks. The default
  stages are only `ruff,pytest`; name the rest with `--stages`. Logs go under
  `~/.pt/gates` by default, never `/tmp`. From an agent shell run it with
  `--execute` as a background task (`--detach` only when it must outlive the
  session). Read its `summary.txt`. Neither `frozen=NO` nor `frozen=UNKNOWN`
  counts as evidence.
  The suite is never piped through `tail`.
- `scripts/examples-gate.sh` runs every offline example against its documented
  result inside a bubblewrap (`bwrap`) private network and refuses to run
  without one. `summary.txt` records one PASS, FAIL, NOTRUN or SKIP line per
  case.

## Test Verification Policy

### Choosing what to run

- Choose tests by the reach of the change: the affected tests, plus every
  whole-tree gate in the table below whose inputs could change.
- Run the full `pytest tests/` before merging a change those checks cannot
  bound: shared runtime behavior, contracts, schemas, plugin registration,
  graph construction, or test/scan infrastructure. A builder in the
  maintainer's workflow does not run it: it names the unbounded change in its
  hand-off, and the branch lead runs the full gate once on the joined tree.
- An isolated test, fixture, documentation or frontend change does not
  automatically need the Python full suite. If the full suite already passed
  on the same production tree, verify a later isolated test repair with its
  focused tests and negative controls; do not rerun the suite merely to turn a
  diagnosed unrelated flaky failure green.
- State the scope and limits of the checks you ran.

### Whole-tree gates

These tests compare the entire tree with an exact expected set, so a change
that is locally green can still fail one. Find your change here and run the
gate. Before you change a pin, or if a gate goes red, read that gate's section
in [CONTRIBUTING.md § Whole-tree gates](CONTRIBUTING.md#whole-tree-gates-and-conventions-you-will-hit):
it says how to re-pin, and which pins must be regenerated by their tool and
never edited by hand.

| If you touch | Run |
|---|---|
| any `getattr`, `hasattr` or `getattr_static`, tests and scripts included | `tests/unit/elspeth_lints/test_masquerade_gate.py`; under `web/sessions` or `web/composer` also `tests/unit/web/test_sessions_composer_attribute_contracts.py` |
| a `dict[str, Any]`-style annotation (`Mapping`, `object` too) in `src/elspeth` | `python -m scripts.check_contracts --census-base "$(git merge-base HEAD refs/remotes/origin/main)"` |
| any file under `src/elspeth/plugins/` | recompute any affected plugin `source_file_hash` after `ruff format`, then `tests/integration/core/dag tests/unit/architecture tests/unit/plugins/test_process_path_type_error_gate.py`; a new plugin has its own checklist |
| evidence that a transform puts into its result under `src/elspeth/plugins/` | `python -m elspeth_lints.core.cli check --rules audit_evidence.bounded_transform --root src/elspeth` |
| Jinja or template rendering, or an `except TIER_1_ERRORS` handler | `tests/unit/plugins/infrastructure/test_template_call_sites.py`, `tests/unit/engine/test_executors.py::TestReRaiseGuardPattern` |
| a `raise` in `core/dag/` or `core/config.py`, or a settings `Field(...)` constraint | `tests/unit/scripts/cicd/test_runtime_rejection_parity_gate.py` |
| a string `Literal`, enum or matching string set in `web/composer`, `web/sessions`, `contracts`, `composer_mcp` or `scripts/cicd` | `tests/unit/architecture/test_scoped_literal_copy_gate.py` |
| a Landscape write or its callers | `tests/unit/architecture/test_web_landscape_mutation_fencing.py` |
| a Web method that `tests/helpers/web_reserve_*.py` names | `tests/unit/architecture/test_web_reserve_reviewed_contracts.py`, `tests/unit/architecture/test_web_reserve_reviewed_outlines.py` |
| a Sessions database write | `tests/unit/architecture/test_session_db_mutation_authority.py` |
| schema, SQL, Session or Landscape persistence, or a lock | the `testcontainer` selection (below) |
| `web/composer/no_tool_policy.py` message templates | `tests/unit/web/composer/test_no_tool_policy_segments.py` |
| `@trust_boundary`, `@observation_boundary`, or a test one names (CI-only gate) | `python -m elspeth_lints.core.cli check --rules trust_boundary.tests,trust_boundary.scope,trust_boundary.tier --root src/elspeth` |
| other code in `src/elspeth` that the trust tiers govern | the keyless lint scan (Quick reference), diffed before and after |
| code whose output is hashed or stored as a golden | the tests that own the nearby hash or golden file (`tests/golden/`, the DAG scenario corpus) |
| connection examples | `tests/unit/architecture` |
| `pytest_plugins`, or a test that walks the source tree | `tests/unit/architecture/test_pytest_plugin_targets.py`, `tests/unit/elspeth_lints/test_python_file_walker_authority.py` |
| `.pre-commit-config.yaml` lint hooks | `tests/unit/elspeth_lints/test_pre_commit_triggers.py` |
| the LiteLLM version | `tests/unit/web/composer/test_wire_fidelity_matrix.py` |
| frontend styles | `npm --prefix src/elspeth/web/frontend test`; run Playwright suites one at a time per worktree |

Scratch reproduction tests go in `tests/_scratch/` only: anywhere else under
`tests/` they become input to these gates.

### Selections the default run skips

- `testcontainer`: a green `pytest tests/` says nothing about PostgreSQL. Run
  `pytest tests/ -m testcontainer -n 0` when the table says so. It needs
  Docker and must be serial, because
  `tests/testcontainer/web/conftest.py` shares one container and rejects
  xdist workers.
- `timing_sensitive`: tests that assert wall-clock deadlines or spawn and kill
  real processes. Run `pytest tests/ -m timing_sensitive -n 0`; they can fail
  when the host is busy. CI's Timing-sensitive tests job also excludes
  `slow`, `stress`, `performance`, `testcontainer` and `live_provider`.

Each selection has its own required CI check.

### Running and reading a run

- `addopts` carries `-n 12`, so the bare command is the parallel run. Pass
  `-n 0` for a single test or a debugger. Xdist disables `pytest-benchmark`.
- On a shared host, run one broad suite at a time. First establish who owns
  the test capacity and check for active suites and host load; use fewer than
  12 workers when capacity is short.
- Write the output to a file with a unique, lane-private name and read the
  exit code: `pytest tests/ > "$log" 2>&1; echo "exit=$?"; tail -50 "$log"`.
  Never report a result from `grep`, `tail` or piped output: a pipe masks the
  exit code and buffering hides failures in progress.
- Do not claim "zero failures", "suite green" or "passes in isolation" until
  the process has exited and you have read its exit code.
- `scripts/full-suite-gate.sh --execute` does this for you; read its
  `summary.txt`, not its terminal output.
- Some process-death, peer-lease and resume tests are flaky under parallelism
  (elspeth-0077cb7789). For a red in `tests/e2e/recovery`,
  `tests/integration/pipeline` or `tests/unit/engine/orchestrator`, re-run the
  named test with `-n 0`. If it passes, compare your failure set with the same
  run on your base commit before drawing a conclusion.

## Gotchas

Which tests and whole-tree gates to run is under
[Test Verification Policy](#test-verification-policy).

### Trust tiers and the lint gate

- Trust tiers: Tier 1 is our own audit data and owned types (crash on any
  anomaly), Tier 2 is pipeline row data (a bad value fails its row, never the
  run), Tier 3 is external data (validate at the boundary). Read
  [Data Trust and Error Handling](docs/guides/data-trust-and-error-handling.md)
  before writing code that handles any of them.
- Validate by trust domain ([ADR-032](docs/architecture/adr/032-validate-by-trust-domain.md)):
  nominally type what ELSPETH owns (`isinstance` against a concrete class we
  define), parse what it does not (sentinel `getattr` + value assertions +
  construct an owned type). Never use a `runtime_checkable` Protocol as a
  security or dispatch control: it is structural typing, so an impostor
  passes, widening it silently reclassifies every implementation tree-wide,
  and since Python 3.12 it rejects dynamic-attribute objects such as pydantic
  `extra="allow"` models.
- Treat the trust-tier gate as a catch-obvious-bug-hiding check, not a death
  pact. Review every touched file in full; apply the trust-tier rules to
  production code and clean related tests, config, and docs to house style.
  Use approved boundary metadata only for honest Tier-3 parsing. If one narrow
  finding is genuinely policy-wrong, keep the clearest correct code and leave
  it ready for adjudication. Never add aliases, padding, reordering, dead code,
  or semantic distortion merely to reduce signature churn — binding churn is an
  honest release obligation. Never hand-edit signatures: agents leave or stage
  key-free work and the operator signs when the package or release is complete.
- `elspeth-lints check` exits 2 without an explicit `--rules` selection; scope
  `--root src/elspeth` to select the production source tree. The
  `ELSPETH_JUDGE_METADATA_SIGNATURE_VERIFY_MODE` prefix lets a keyless agent
  run it: verification otherwise demands `ELSPETH_JUDGE_METADATA_HMAC_KEY`,
  which agents must never hold ([O1]). Shape-only verification cannot detect
  forged judge metadata, so a trusted operator context must re-verify before
  claiming signed allowlist clearance. CI does not make that claim.
- A keyless trust-tier scan currently exits 1 with a large finding corpus.
  Compare the corpus before and after your change, not to zero.

### Worktrees and shared checkouts

- Worktrees live under `.claude/worktrees/<name>` and symlink `.venv` to the
  main checkout: a bare `uv pip install` inside one clobbers the main venv, and
  a bare `python`/`pytest` silently imports the MAIN checkout's `elspeth`
  (editable install). `elspeth_lints` lives in a separate source root
  (`elspeth-lints/src/`), so `<worktree>/src` alone still measures the main
  checkout's `elspeth_lints`. Either way is a *confidently wrong* answer, not
  an error. Put BOTH roots on the path and verify `elspeth.__file__` and
  `elspeth_lints.__file__` point into the worktree (the `elspeth-lints`
  console script hardcodes the main venv's interpreter and only honours a
  `PYTHONPATH` the parent exports):

  ```bash
  PYTHONPATH=<worktree>/src:<worktree>/elspeth-lints/src \
    <venv>/bin/python -m pytest ...
  ```

- Do not silently switch a shared checkout onto a task branch; prefer a
  dedicated worktree for branch-scoped work and surface the choice first if
  you must switch. In a shared checkout, stage only your own pathspecs and
  never `git restore`/`clean` files you did not stage.
- Do not use `git stash`; use a worktree or a commit. The agents' Bash guard
  refuses it (except `list` and `show`) in the main checkout; elsewhere it is
  a convention that no git hook enforces.
- `AGENTS.md` and `CLAUDE.md` are tracked so fresh worktrees inherit them;
  commit edits like any other file and review installer-written diffs before
  staging.

### Commits and files

- The pre-commit secret scanner rescans every line of a touched file, so old
  lines can fire on unrelated edits. Append `# secret-scan: allow-this-line`
  to a false positive. Bypassing hooks with `--no-verify` needs the
  maintainer's explicit permission for that commit; without it, fix the
  cause or report the commit as blocked.
- Never commit a `/home/<user>` or `/Users/<user>` path in a tracked file:
  hooks bind to `${CLAUDE_PROJECT_DIR}`, skills resolve the checkout with
  `git rev-parse --show-toplevel`, and tests pin both.
- Directory-scoped guides exist where the details live:
  `examples/AGENTS.md` (how to run every example) and
  `src/elspeth/plugins/transforms/AGENTS.md` (row data vs audit provenance).

## Subagent Reporting

- Brief every subagent to write its findings to a file and return only the
  path plus a short summary: the message channel truncates long reports, and a
  truncated report looks like a complete short one. Use an agent type that can
  write.
- Reviews, inventories, design notes and evidence go in the lane folder,
  `.claude/lanes/<run>/`. It is gitignored, as are `scratch/`, `.scratch/` and
  the planning and review paths under `docs/`. Before writing a deliverable
  meant to be tracked, check that `git check-ignore -v <path>` prints nothing.

## Reporting

- When asked about example or test results, report per-item outcomes (e.g.
  each entry in `examples/`), not the wrapper's exit code.
- Don't overstate severity.
- Mark findings as confirmed or suspected until they are verified.

## Editing Rules

- Do not use `sed`, `awk`, or scripted line-number rewrites to resolve merge
  conflicts or perform multi-line edits. Use the Edit tool or regenerate the
  file.
- Never add `# noqa`, `# type: ignore`, or lint suppressions to make a gate
  pass; fix the underlying issue or report it as blocked.

## No brittle text matching

Never decide anything by matching full or partial text: no keywords in prose,
endings, prefixes, word pieces or guesses at intent, not even as defence in
depth. Partial matches are the worst kind: a paper about monkeys gets blocked
for security reasons because "monkey" contains "key". Compare only:

- exact whole names from a closed list;
- fields that their schema or plugin declares;
- whole known values;
- key formats that their maker built to be recognised, each with positive and
  negative tests.

Parsing a defined syntax, such as a file extension or a URL, is not matching.
Plugins may offer full and partial text matching as a function, such as a
keyword filter or a document search. ELSPETH only exposes it: the user chooses
the words and carries the risk. What a plugin decides for itself, such as what
an error means or what is a secret, still follows the rule.

If none of these fits, the thing cannot be detected reliably: say so and record
the accepted risk instead of building a match. When you remove such a match,
search for its siblings and name the ones that stay.

## Working alongside other agents

Several agent sessions share this repository and its machine. If you are the
integration monitor, a branch lead or one of their subagents, read the short
version of the [integration book](docs/maintainer/integration-book.md) before
your first test run, hand-off or merge. These rules bind every session:

- Do not kill, delete or change a process, worktree, branch or shared state
  you do not own, or cannot cheaply undo, without the owner's agreement or the
  independent check described there (section 9).
- Never wrap a lane runner in `timeout`. Bound a wait with
  `scripts/wait-for --max-wait`, which leaves the run alone.
- Never edit a running script in place: write the new version beside it and
  `mv` it over.

## Commit Hygiene

- Before every commit, run `git status --short` and confirm the staged set.
  Never stage `.claude/lanes/`, dry-run artifacts, scratch logs, or build
  output. `scripts/branch-safety-check.sh` checks the staged set for exactly
  those paths, for user-home paths, and for credential-shaped strings; run it
  before every commit, rebase or push.
- Run the lint gate (ruff) locally before pushing; do not rely on CI to
  surface unused imports or formatting.

## Shared CI runners

CI uses GitHub-hosted Ubuntu runners. Manual live-provider acceptance uses
temporary AWS runners. Do not push a release branch (e.g.
`release/0.8.N+1`) until its predecessor (`release/0.8.N`) has landed. Push
only when the branch can actually merge, and say why the push is needed before
doing it.

## Scope Discipline

- The reported defect is the deliverable. Do not ship a cosmetic or adjacent
  change while deferring the actual fix into new tickets unless the developer
  approved that split first.
- If the smallest change that actually fixes the defect turns out to be out
  of scope, stop and say so plainly. Filing follow-up tickets is not a
  substitute for reporting that the fix did not land.
- Confirm the target version and branch before editing docs, changelogs or
  release notes. Which release a change belongs to is a decision to check,
  not an inference from the current checkout.
- This is not a budget cap. Wide dispatch and deep analysis are standing
  policy for the maintainer's own agents
  ([docs/maintainer/toolchain.md](docs/maintainer/toolchain.md) § Standing
  authorization); this section constrains what you hand back, not what you
  spend getting there.

## Project delivery posture

There is no backwards compatibility before 1.0; 1.0 will carry full
backwards compatibility. Do not write migration code, dual reads or fallback
parsers for older versions or formats. The maintainer may make a one-off
exception for a specific need; that does not change the policy. What still
holds:

- state every breaking change, and any reinspection or reconstruction an
  upgrade needs, plainly in the upgrade notes;
- keep the current preserve/refuse contracts: a store or record the release
  cannot read is refused, never silently reinterpreted;
- corrupt or unrecognised stored data fails closed: a reader accepts only the
  shapes the current code writes. A store from an older release is either
  refused or migrated by hand, and the break is stated in the upgrade notes;
- this policy grants no authority to run migrations, reset, wipe or downgrade
  any store. Those need the maintainer.

ELSPETH is pre-release software maintained by a single developer. Keep a
process, gate, or document only when it materially improves at least one of:

- reliability of code or tests;
- integrity of code, tests, data, audit evidence, or documentation; or
- supportability of code, deployments, operations, or user workflows.

Plans, run sheets, test procedures, runbooks, and incident diagnostics are
useful process documents and stay when they help build or operate the system.
Update or delete them normally as the system changes.

Do not create signed or sealed plan packages, plan hash manifests, review
receipt sidecars, approval chains, role handoffs, or equivalent organisational
ceremony for documents that will be updated or deleted. This does not prohibit
signatures, checksums, audit chains, or admission gates that protect actual
code, releases, exports, runtime data, or deployed artifacts. If removing a
practice is a marginal call or may discard a real safeguard, surface the tradeoff
to the developer before removing it.

Audit grade is a characteristic of the product, not of the project's own
tooling ([ADR-046](docs/architecture/adr/046-audit-grade-is-a-product-characteristic.md)).
Issue trackers, code maps, hooks, scan stores, and installed helpers get
ordinary hygiene: purge, delete, reset, or uninstall with the tool's own verbs
(or direct SQL/`rm` when it has none) and report it — no status-semantics
debates for tool-internal rows, no ADR for a cache, no backups staged as
evidence. Destructive shared-state actions still get an operator go-ahead;
what is removed is the ceremony, not the check. Adding or removing a tool that
carries standing agent instructions is still a recorded decision
([ADR-043](docs/architecture/adr/043-project-tooling.md)).

## Composer invariants (non-negotiable)

Two rules govern every change to the Web Composer. Neither is subject to a
latency, cost, or convenience argument. If you believe you need an exception,
STOP and ask the developer before writing code.

**1. The LLM does the job. No composer path bypasses the provider.**
ELSPETH must never synthesize, template, route, match, or otherwise derive
pipeline structure server-side in place of the planner. If the planner is slow,
wrong, or wasteful, that is a planner defect to diagnose — not a reason to
remove the planner from the path. A server-authored graph that reaches the user
as a proposal is banned regardless of what it is called (sketch, recipe, router,
fallback, fast path, synthesis) and regardless of whether it is later
superseded. `provider="server"` must not author pipeline structure.

**2. There are no tutorial-special paths. None. Ever.**
The tutorial runs the same backend as every other session
([ADR-031](docs/architecture/adr/031-tutorial-is-a-fixed-script-canary.md)). No
tutorial-only normalization, short-circuit, prompt, or code branch. A defect
visible in the tutorial is a defect in the composer.

Both rules are absolute in the composer's authoring path. They do not prohibit
server-side *validation*, *rejection*, or *redaction* of what the planner
produces, nor the required-control admission gates that protect runtime data.

Standing review trigger (operator ruling 2026-09-02): any latency or cost
optimization touching the rootless or tutorial entry path gets per-TRANSITION
provider-call scrutiny before it lands — both prior invariant violations
(`b073d248e`, `9700470e2`) were latency fixes on exactly this chokepoint, and
the first evaded detection for 26 days because the gate counted calls per
walk. If the trivial case feels too slow, that is a planner-brief defect to
fix (see elspeth-63cf3803e6), never a reason to route around the provider.

## Operator signature verification (tier-model allowlist signing)

CI does not run the signed trust-tier check or the historical blanket ratchet;
its green covers only the checks that run, not operator signature clearance.
Fix tier-model defects as you find them, do not add drift, and compare keyless
finding sets before and after a change. An agent must NEVER hold
`ELSPETH_JUDGE_METADATA_HMAC_KEY` (the [O1] custody rule), judge signing never runs
in CI, and nobody hand-edits a `judge_metadata_signature`: agents stage
key-free through the `elspeth-judge` MCP server and the operator signs with
`elspeth-lints sign-bundle` / `rekey`. Stage a worklist only when the
maintainer asks for one, then once, on the final tree; until then record
tier-model signature churn in each hand-off as an operator obligation and stage
nothing. An xfailed signature test is not a defect to fix; leave it as it is.
The full workflow is the
[judge-signature workflow](.agents/skills/judge-signature-workflow/SKILL.md).

## Shared issue tracking

GitHub Issues is the project's shared system of record. Use the repository's
issues and pull requests to coordinate work; confirm the repository and issue
number before updating a record. Local archives and legacy `elspeth-*`
identifiers are historical evidence, not GitHub issue numbers.

The maintainer is triaging the archived backlog and will upload it separately.
Do not automatically import, publish, or close those records during tool cleanup.
