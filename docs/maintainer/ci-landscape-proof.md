# GitHub Actions CI and Landscape proofs

[CI](../../.github/workflows/ci.yaml) runs sixteen ordinary shards and calls the
[Landscape proof workflow](../../.github/workflows/landscape-long-run.yml).
Both use GitHub-hosted `ubuntu-24.04` runners. Each ordinary and Integration
shard runs two pytest workers. The three `Integration (shard N)` jobs feed
one required check named `Integration Tests`. It fails if a shard fails or
is cancelled. An authorised Integration skip also skips the closing job.
`CI Success` checks both results against the release gate's skip decision.

Repository permissions and approval for all external contributors still
apply. Maintainers review fork code and workflow changes before moving them
onto a repository branch.

This CI package is independent of release activation. It does not change the
package version, schemas, production behavior, runner access or required-check
settings. Qualification uses native checks on the candidate's exact commit.
Pull request evidence binds to the PR head. Push evidence binds to the pushed
commit identified by the event.
Start full CI on a release PR using the
[branch protection runbook](../runbooks/ci-branch-protection.md#qualify-a-release-pull-request).

## Selection and evidence

One CI run can use at most 12 runners at once for jobs with limits of an
hour or more. Up to four ordinary shards run alongside three Landscape
proofs, three of the four PostgreSQL shards, Playwright and either static
analysis or the gateway. The gateway waits for static analysis. The three
Integration shards and one timing job wait for all ordinary shards.
Shorter jobs and other workflow runs count separately.

Container tests that open managed payload stores use the host mount under
`$RUNNER_TEMP` to keep payloads off the container overlay. PostgreSQL tests
use that host path for Docker bind mounts. The preparation script verifies
directory permissions before pytest starts.

Each proof job runs one of these existing cases serially:

| Case | Test in `test_web_landscape_mutation_fencing.py` |
| --- | --- |
| `no-escape` | `test_no_mutation_alias_wrapper_dynamic_or_raw_write_escape_exists` |
| `reserve-actual-sources` | `test_required_work_reserve_admission_on_actual_sources` |
| `protected-formal-recovery` | `test_required_work_reserve_rejects_protected_instance_formal_recovery` |

Ordinary and proof producers first collect `tests/` using normal marker selection. The
[partition helper](../../scripts/ci_test_shards.py) requires exactly these
three marked cases. Ordinary shards exclude them and each proof producer
selects exactly one. The ordinary shards and the local default selection
include the engine sweeps. The Integration job deselects those sweeps by
function anchor. CI collects and measures coverage on Python 3.14.

Ordinary assignment uses deterministic longest-estimated-first scheduling from
the [duration profile](../../config/cicd/pytest-duration-profile.json). Ties
use node ID and then shard index. Native collection order is preserved inside
each bucket. Only collected IDs are assigned; absent profile entries use a
positive default, and obsolete entries add no tests. The profile records its
earlier uncovered Python 3.13.15 JUnit source and digest, and separately records
the full-gate JUnit source and digest for the engine sweeps. Some source
IDs came from release-side test extractions that are not prerequisites of this CI port.
These are scheduling estimates, not measured balance or wall-clock predictions
for main. Refresh exact ID mappings when moving tests; do not rewrite provenance
to imply a measurement that was not performed.

Schema-4 manifests bind checked-out HEAD, native run and attempt, interpreter,
producer role, partition, shard, assignment algorithm and profile digest.
The expected HEAD is `CI_CHECKOUT_SHA` (the PR head SHA) for pull requests and
`GITHUB_SHA` for pushes. Ordinary and proof producers must agree on the complete marker-selected
collection. Each proof must record a successful singleton call; pytest exit
zero alone is insufficient. Coverage databases must match finalized hashes
and contain executed source lines.

The consumer requires sixteen ordinary and three proof producers for the 3.14
lane, verifies their disjoint complete union and re-derives the weighted
assignment. It also requires a separate, disjoint timing-sensitive selection
with a recorded outcome for every test and at least one pass. It combines
coverage from all three groups. Existing coverage floors remain
85% overall, 92% Landscape, 99% canonical, 90% orchestrator and 62% contracts.
Both the coverage job and `CI Success` require successful ordinary, proof and
timing job results. Neither missing evidence nor a skipped producer is success.

Artifacts have seven-day retention and attempt-qualified names:
`ordinary-shard-{version}-{index}-attempt-{attempt}`,
`landscape-proof-{case}-{version}-attempt-{attempt}` and
`timing-shard-{version}-attempt-{attempt}`. The consumer selects the
highest observed attempt before opening its content. A superseded malformed
artifact cannot block a valid retry, but missing, corrupt, failing or unfinalized
selected evidence is rejected. It never falls back to an older success. Native
job results remain necessary because an artifact consumer cannot discover a
failed rerun that uploaded nothing.

## Execution and qualification

The [Linux supervisor](../../scripts/ci_proof_progress.py) reports elapsed child
lifetime, including collection, every 30 seconds. Heartbeats show liveness,
not forward progress or an ETA. Terminal evidence contains wall time,
reaped-process CPU, child status, cancellation and cleanup outcome. Success
requires successful completion with the process group gone. Timeout returns
124; incomplete cleanup or abandoned descendants returns 125; cancellation
returns `128 + signal`. Cancellation during publication invalidates terminal
evidence.

Up to three proofs run concurrently. Each has a provisional process cap of
14,400 seconds and a job cap of 350 minutes including setup and upload.

Focused tests cover partition identity, retry recovery, coverage binding,
failure propagation and process cleanup, with negative controls. Native
candidate CI must additionally establish collection parity, all three long proofs,
the complete 3.14 coverage union and every protected required context. Neither
source review nor fixture-only tests establish those broader results.
