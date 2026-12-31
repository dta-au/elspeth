# Reproducible State Engine Assessment Program

This is the executable operator guide for a state-engine assessment. Run every
command from the repository root unless a step says otherwise. The checked-in
`scripts/state_engine_assessment.py` command is the sole catalog and package
validator; do not copy its rules into a dated package or another document.

## Quick start

1. Read this page, the [criteria](completeness-criteria.md), the
   [architecture](architecture.md), and the
   [proof catalog](proof-catalog/README.md).
2. Initialize a full v3 package, or materialize an allowed delta from its
   parent.
3. Capture the exact baseline and environment before executing evidence.
4. Execute exact command vectors and retain honest limitations.
5. Have independent architecture, evidence, and future-agent readers review
   the package.
6. Run the catalog, selector, package, evidence, and link checks below. Update the hub only after material
   review findings are resolved.

## 1. Choose mode and initialize

Use local Canberra time in `YYYY-MM-DD-HHMM` form:

```bash
STATE_ASSESSMENT_ID="$(TZ=Australia/Canberra date '+%Y-%m-%d-%H%M')"
STATE_ASSESSMENT_DIR="docs/architecture/state_engine/assessments/${STATE_ASSESSMENT_ID}"
PYTHONPATH="$PWD/src" .venv/bin/python scripts/state_engine_assessment.py \
  init-full --catalog docs/architecture/state_engine/proof-catalog/v3/catalog.json \
  "${STATE_ASSESSMENT_ID}" "${STATE_ASSESSMENT_DIR}"
```

`--catalog` is mandatory and repository-relative. There is deliberately no
implicit current-catalog fallback. The first full v3 publication
(2026-08-15-0537) switched the maintained pointers to v3; v1 and v2 remain
frozen historical inputs addressed explicitly by path.

The initializer creates a fully materialized 73-leg v3 manifest plus readable
README, evidence, and review templates. It refuses any pre-existing destination
(including a symlink) and stages the files in a sibling directory. It then
claims the destination with an atomic no-replace `mkdir`, moves the staged files
into that reservation, and creates `.state-engine-assessment.ready` last. A
visible directory without that exact completion marker is an incomplete
reservation, not a valid package.

Use `full` when the catalog, architecture, state vocabulary, transaction
boundaries, support profiles, or global verdict may change. A delta is also a
fully materialized manifest, never a sparse patch. It names
`parent_assessment` as `{"path": "relative/path/assessment.json", "sha256":
"..."}`, declares each changed proof cell in `changed_tuples`, and declares
changed gates in `changed_gate_ids`.

A changed tuple contains `leg_id`, `dimension_id`, `case_id`, and
`profile_case`. Copy the parent, change the assessment/baseline identity, and
rerun or remove evidence for every affected cell. The validator compares
normalized cell status plus referenced evidence content and gate records to the
parent. Undeclared changes fail. A delta cannot change catalogs or declare the
global engine complete.

## 2. Capture Git identity

New assessments use an explicit baseline provenance mode. Use `current` for
the Task 3 assessment and ordinary new assessments: repository root, origin,
branch, commit, and tree must all match the validating checkout, and the
non-document worktree must be clean. Use `historical` only for retained-object
validation: it records only a full commit and its tree, both of which must
resolve in the repository. Do not copy historical root, branch, or remote labels
into that mode as though they were current facts. Environment and structural
snapshots are recorded observations in either mode, not live identity claims.

Prefer a clean dedicated worktree at the exact commit. Capture:

```bash
git rev-parse HEAD
git rev-parse 'HEAD^{tree}'
git branch --show-current
git remote get-url origin
git status --porcelain=v2 --branch --untracked-files=all
git worktree list --porcelain
git submodule status --recursive
```

If relevant uncommitted changes exist, stop and use a clean worktree or retain
the complete overlay outside the worktree before creating package files:

```bash
STATE_CAPTURE_DIR="$(mktemp -d)"
git status --porcelain=v2 --branch --untracked-files=all \
  >"${STATE_CAPTURE_DIR}/worktree-status.txt"
git diff --binary >"${STATE_CAPTURE_DIR}/unstaged.patch"
git diff --binary --cached >"${STATE_CAPTURE_DIR}/staged.patch"
git ls-files --others --exclude-standard -z \
  >"${STATE_CAPTURE_DIR}/untracked.paths.z"
tar --null --verbatim-files-from -czf "${STATE_CAPTURE_DIR}/untracked.tar.gz" \
  -T "${STATE_CAPTURE_DIR}/untracked.paths.z"
sha256sum "${STATE_CAPTURE_DIR}"/*
```

Retain the patches, path list, and archive when an untracked or modified file
can affect behavior. A hash-only list cannot reconstruct untracked content.
Never claim a dirty run is reproducible from a commit alone.

## 3. Capture environment identity

Record values, versions, paths, and SHA-256 digests without capturing secrets:

```bash
date --iso-8601=seconds
printf '%s\n' "${TZ-unset}" "${LANG-unset}" "${LC_ALL-unset}"
uname -a
.venv/bin/python --version
.venv/bin/python -c 'import multiprocessing, platform, sys; print(sys.executable); print(platform.python_build()); print(multiprocessing.get_start_method(allow_none=True))'
.venv/bin/python -m pytest --version
uv --version
git --version
.venv/bin/python -c 'import sqlite3, sqlalchemy; print(sqlite3.sqlite_version); print(sqlalchemy.__version__)'
sha256sum pyproject.toml uv.lock
```

The manifest records only explicitly safe environment name/value pairs needed
to reproduce an evidence command. Redact values at capture time; a hash of a
secret is still sensitive evidence and does not belong in the package.

## 4. Capture structural and tracker state

Inspect callers, definitions, and references in the assessed checkout. Record
the commit, capture time, commands, and any search limitations. Absence from a
text search alone is not unreachability evidence.

Capture the relevant GitHub Issues with complete, paginated queries. Retain
the query, repository, issue URLs, captured fields, and capture time. Legacy
`elspeth-*` identifiers remain archival references until separately triaged
and imported; do not treat them as GitHub issue numbers.

Prefer a complete issue export when tracker identity is load-bearing. Record the
capture time, command/query, atomicity limitations, byte size, and SHA-256. A
truncated session-context screen is orientation, not canonical evidence.

## 5. Validate catalog identity

The current catalog is `proof-catalog/v3/catalog.json`. Validate its complete
contract and record its digest:

```bash
PYTHONPATH="$PWD/src" .venv/bin/python scripts/state_engine_assessment.py \
  validate-catalog docs/architecture/state_engine/proof-catalog/v3/catalog.json
PYTHONPATH="$PWD/src" .venv/bin/python scripts/state_engine_assessment.py \
  validate-selectors docs/architecture/state_engine/proof-catalog/v3/evidence_selectors.json \
  --catalog docs/architecture/state_engine/proof-catalog/v3/catalog.json
sha256sum docs/architecture/state_engine/proof-catalog/v3/catalog.json
```

This operation rejects duplicate JSON keys; wrong leg, dimension, gate, or
profile identity; invalid state-store/deployment/lifecycle references; runtime
enum drift; and a first-party plugin inventory that differs from live
discovery. Normal `json.load` alone is insufficient because it silently
overwrites duplicate keys.

The v3 applicability axis is explicit per cell. Evidence coverage and overrides
name an exact `(leg_id, dimension_id, case_id, profile_case)` cell. A passing SQLite
cell does not promote the corresponding PostgreSQL cell, or vice versa.

## 6. Execute evidence

Run production-boundary evidence first, then direct repository detail. Use
argument vectors in `assessment.json`; the Markdown command is a readable
rendering, not the authority.

For pytest evidence, load the checked-in profile reporter. The selected trusted
test must call `state_engine_profile.observe_sqlite(live_connection,
deployment=...)` or `observe_postgresql(live_sqlalchemy_connection,
deployment=...)` at the runtime boundary. The reporter derives the catalog
profile identity, queries SQLite with `SELECT sqlite_version()` or PostgreSQL
with `SHOW server_version`, adds the exact `elspeth_node_id` property to every
JUnit testcase, classifies every collected node as pass, fail, error, skip,
XFAIL, or XPASS, records warning provenance, and writes the retained profile
report. Deployment remains an explicit trusted-test assertion bound to the
probe node; it is not a manifest or free-form CLI label.

Run the evidence once, then derive the retained node index from the
machine-produced profile report:

```bash
STATE_EVIDENCE_ARTIFACTS="${STATE_ASSESSMENT_DIR}/artifacts"
STATE_EVIDENCE_NODES="${STATE_ASSESSMENT_DIR}/nodes"
STATE_PYTHON="$(.venv/bin/python -c 'import sys; print(sys.executable)')"
mkdir -p "${STATE_EVIDENCE_ARTIFACTS}" "${STATE_EVIDENCE_NODES}"
"${STATE_PYTHON}" -m pytest -n 0 -q \
  -p scripts.state_engine_profile_reporter \
  --state-engine-profile-report="${STATE_EVIDENCE_ARTIFACTS}/EV-001.profile.json" \
  --junitxml="${STATE_EVIDENCE_ARTIFACTS}/EV-001.junit.xml" \
  tests/path/test_file.py::test_exact_node \
  >"${STATE_EVIDENCE_ARTIFACTS}/EV-001.stdout" \
  2>"${STATE_EVIDENCE_ARTIFACTS}/EV-001.stderr"
jq -r '.node_ids[]' \
  "${STATE_EVIDENCE_ARTIFACTS}/EV-001.profile.json" \
  >"${STATE_EVIDENCE_NODES}/EV-001.txt"
sha256sum \
  "${STATE_EVIDENCE_NODES}/EV-001.txt" \
  "${STATE_EVIDENCE_ARTIFACTS}"/EV-001.*
```

Record the exit code even when the command fails. Do not hide skips, xfails,
warnings, service absence, or nondeterministic timing.

Rerunning a published record's evidence: rewrite the output-transport
arguments (`--junitxml`, `--state-engine-profile-report`) to throwaway paths
outside the repository before replaying any recorded argv — the recorded paths
ARE the retained evidence, and a verbatim replay overwrites what it is
verifying. File permissions do not protect you here: git records plain file
modes, so a fresh clone's evidence files are writable regardless of how the
capture worktree shipped them. Honor any reproduction preconditions the
package's `evidence.md` declares (quiet-host load bars for
contention-sensitive process probes, interpreter version, safe environment),
and compare a rerun to the retained `profile.json` by node identities and
outcomes — the JUnit carries timestamps and hostnames and will never
byte-match. Know the reporter's silent fail-closed signature: a rerun that
prints "N passed" but exits 1 with empty stderr and no profile report means
the reporter's session gate fired (no probe observation, the probe node was
not in your selection, or an outcome/node mismatch), not that the tree
regressed.

## 7. Attach evidence to proof cells

Evidence may cover only the exact cells its assertions prove. Each record says
what it establishes and does not establish. Use these minimum standards:

- production entry: real caller, not helper-only construction;
- rollback: before/after images include scheduler, events, coordination,
  outcomes, branch loss, effects, attempts, and external visibility as
  applicable;
- concurrency: independent connections/processes with a bounded completion
  oracle;
- crash/restart: a fresh object/process against the same durable store;
- boundary composition: a representative supported plugin or orchestration
  boundary, not a mock-only/helper-only seam;
- read model: positive and negative truth-table arms, exact expiry boundary,
  owner/run scoping, deduplication, and ordering;
- profile case: the evidence actually uses the named backend/deployment pair.

PB-10 requires seven separate semantic cases for row-union release. TS-19,
RM-14, and F-14 require the durable `ABANDONED` contract to be distinguished
from decided terminal outcomes, ordinary pending work, and illegal re-entry.

## 8. Classify gaps and tracker ownership

Every unresolved cell records a reason, observable exit gate, and
`owner_issue`. Use `null` when genuinely unowned. Create or update a GitHub
issue for a coherent confirmed defect or actionable remediation theme; do not
create one issue per unknown proof cell. A closed evidence-package issue is
historical context, not the owner of broader residual work.

GitHub issue status is live and mutable. Store the issue ID and captured snapshot;
do not copy current assignment or priority into evergreen architecture prose.

## 9. Review and iterate

Dispatch independent readers for the architecture, evidence, and future-agent
lenses defined in the framework. Use `templates/review-record.md`. For each
material finding:

1. reproduce or inspect the cited evidence;
2. accept, reject, or narrow it with a concrete reason;
3. change the catalog, assessment, evidence, or prose as required;
4. rerun affected commands;
5. request re-review from a fresh reader.

Do not treat reviewer names, approvals, or signatures as correctness evidence.
The final review record must contain the exact line `Review outcome: complete`;
the package validator rejects a pending record.

## 10. Direct package validation

Before updating the hub, run the package, retained-evidence, and link checks:

```bash
STATE_ASSESSMENT_PATH="${STATE_ASSESSMENT_DIR}/assessment.json"
PYTHONPATH="$PWD/src" PYTHONOPTIMIZE=0 .venv/bin/python \
  scripts/state_engine_assessment.py validate-package "${STATE_ASSESSMENT_PATH}"
PYTHONPATH="$PWD/src" .venv/bin/python scripts/state_engine_assessment.py \
  collect-evidence "${STATE_ASSESSMENT_PATH}"
PYTHONPATH="$PWD/src" .venv/bin/python scripts/state_engine_assessment.py \
  check-links
git diff --check
```

`validate-package` rejects duplicate keys, namespace or profile drift, omitted
legs, unsupported evidence promotion/N/A, dangling coverage, invalid gate
mappings, dishonest derived verdicts/counts, altered artifacts or node indexes,
and a human proof matrix that contradicts the manifest. Its order is: validate
catalog identity; validate the exact assessment schema and completion marker;
validate catalog bindings, leg identity, and full/delta mode; validate baseline
and environment; validate review and placeholders; validate retained evidence;
derive changed tuples, gates, and proof cells; validate any delta parent; then
recompute totals, verdict, and the human proof matrix. Current provenance also
refuses any committed or uncommitted difference outside `docs/`.

`collect-evidence` is intentionally a compatibility name for static retained-
evidence validation. It executes no recorded command and imports no project
test module. It uses the same command/environment/artifact authority as
`validate-package`: exact trusted reporter plugin and output paths, closed safe-
environment names, existing current-checkout selectors, exact JUnit testcase
node properties, exact node-index equality, runtime profile provenance,
machine-derived outcome/warning counts, and artifact digests. XFAIL is not
collapsed into skip and XPASS is not collapsed into pass. Human stdout is not
parsed for result counts. This removes process-containment and stdout-parsing
claims from the validator; executing evidence remains the explicit operator
step in section 6.
`check-links` checks repository-relative Markdown links under the state-engine
documentation and `docs/README.md`; absolute paths, repository escapes, and
symlink inputs/escapes are invalid for inline links and reference definitions.
These are direct assessment operations, not unit tests for a document package.

## Schema 3 protected-live ingestion

Catalog v3 uses assessment schema 3. Before any evidence run, freeze executable
commit `F` and enumerate every prospective docs file in
`baseline.publication_paths`, including `assessment.json` and the deterministic
per-lane evidence filenames. Validation accepts either the exact prospective
docs overlay while `HEAD == F`, or a clean publication commit whose sole parent
is `F` and whose complete changed-path set equals `publication_paths`.

A downloaded workflow artifact is untrusted input. It must contain exactly
`manifest.json`, `junit.xml`, `profile.json`, `nodes.txt`, and
`scrub-report.json`; raw stdout and stderr are not evidence-envelope members.
Use a read-only token with Actions and repository metadata access, then ingest
one frozen selector lane:

```bash
export ELSPETH_GITHUB_ACTIONS_READ_TOKEN="<read-only token>"
PYTHONPATH="$PWD/src" .venv/bin/python scripts/state_engine_assessment.py \
  ingest-live-evidence "$STATE_ASSESSMENT_PATH" /path/to/downloaded-artifact \
  --lane protected-live-source-aws_s3-default
unset ELSPETH_GITHUB_ACTIONS_READ_TOKEN
```

The operation queries GitHub independently for the repository, protected
default branch, workflow-dispatch run and attempt, successful job, and named
artifact. It downloads the API-selected archive, verifies the API-reported
digest over those bytes, safely checks the exact five regular archive members,
and byte-compares them with the supplied directory. It also re-derives the
workflow digest at `F`, requires the exact selector profile, resources, nodes,
and proof cells, validates JUnit/profile counts, and requires a successful
canary scrub. The manifest may describe these facts but cannot authenticate
them. No credential value, resource URL, provider body, stdout, or stderr is
written to the assessment.

The command writes `live-<lane-id>.*` files only at paths frozen in
`publication_paths` and appends one schema-3 evidence record. It does not run a
workflow, prove that an unavailable lane passed, or substitute local
testcontainers for the PostgreSQL 16 AWS Landscape profile.

## Historical rerun

### Strict v1 rerun

The v1 catalog and its 68-leg packages are immutable historical evidence. Use
this path only when an assessment has a v1 manifest and recorded hashes:

1. Verify the v1 catalog digest, assessment manifest, node indexes, retained
   overlays, and evidence artifact hashes that exist in the package-bearing
   checkout.
2. Create a separate detached worktree at the recorded behavioral commit and a
   worktree-local environment. Never use the primary checkout's editable
   installation for a historical rerun.
3. Reconstruct a recorded behavioral overlay, if any, and verify its digest.
4. Compare environment facts, then execute the literal recorded argument
   vectors. Rewrite only output transport (`--junitxml`, stdout, and stderr) to
   a new `reruns/<timestamp>/` directory; preserve every selector and behavioral
   option.
5. Apply each record's `safe_environment`, timeout, and relative working
   directory. Treat historical tracker/index captures as evidence and new live
   state as a separate observation.
6. Compare deterministic artifacts by hash and logs/JUnit by declared semantic
   fields. Write a divergence report without modifying the original assessment
   or retained artifacts.
7. Rewrite the output-transport arguments (`--junitxml`,
   `--state-engine-profile-report`) to throwaway paths outside the repository
   before replaying any recorded argv: the recorded paths are the retained
   evidence, and a verbatim replay overwrites what it is verifying. Honor any
   reproduction preconditions the package declares (for example, a quiet-host
   load bar for contention-sensitive process probes).

The maintained v3 catalog checks the checkout's current plugin inventory and
runtime vocabulary. Frozen v1/v2 catalogs retain their historical contracts and
do not consult current live inventory; v2 also retains its historical vocabulary
and execution-profile pin. Validate historical identity in the package-bearing
checkout; execute historical behavior in the detached baseline worktree.

### Legacy best-effort reconstruction

Pre-v1 packages may have no catalog, manifest, node index, overlay, or artifact
hashes. Do not pretend those fields exist. Recover the named Git document with
`git show <commit>:<path>`, create a detached worktree, execute only literal
commands preserved in the package, and mark every missing identity or artifact
`unreproducible`. Store the rerun and divergence report separately; never
rewrite a legacy result into v1 or v2 form.

## Failure handling

- incomplete source inspection: record the limitation before structural claims.
- missing external credentials: mark affected cells unknown; do not infer pass.
- dirty unrecorded worktree: stop or capture the complete overlay.
- interrupted command: retain partial output as failed evidence and rerun under
  a new evidence ID.
- contradictory source/docs/tracker: open `HG-10`; do not choose the convenient
  surface silently.
