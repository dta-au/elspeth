# ADR-038: Non-Terminal ABANDONED Path — Run-Death Fate Decision for Undecided Tokens

**Date:** 2026-08-06
**Status:** Accepted
**Deciders:** ELSPETH maintainers
**Tags:** contracts, audit, row-outcomes, run-lifecycle, amends-adr-019

## Context

ADR-019's two-axis terminal model gives a failed token exactly one fate,
`(FAILURE, UNROUTED)`, and exactly one non-terminal path, `BUFFERED`
("hasn't decided yet"). legacy issue tracker `elspeth-b4254f9a01` (child of
`elspeth-82d4c5146c`) documents the gap between those two: a token whose
fate **nothing will ever decide**, on a run that will never resume, has no
honest representation.

The reproduced symptom (pinned by
`tests/integration/audit/test_contract_violation_token_outcomes.py::test_aggregation_count_flush_violation_abandons_tokens_at_finalization`
— renamed when the abandoned-path fix landed; the rename history lives in that test module's docstring):
a count-triggered aggregation flush raises `PluginContractViolation` from
input-schema validation (`engine/executors/aggregation.py::_validate_batch_inputs`)
while the source is still `loading`. The run crashes and finalizes FAILED;
the buffered tokens keep only their non-terminal `(NULL, BUFFERED)`
acceptance rows; run accounting reports `pending=N, failed=0,
closure='open'` on a finished run — and a resume attempt is refused with
`IncompleteSourceResumeError` because the source never reached a complete
lifecycle state. The tokens are pending forever, and the audit trail
contains a contradiction: a finished run that claims its work is still in
flight.

> **Note 2026-09-23 (elspeth-5887fb7928, operator ruling B2).** The
> reproduction's vehicle no longer raises: a Tier-2 `PluginContractViolation`
> from the flush's input-schema validation now fails the batch and follows the
> aggregation's `on_error`, so its tokens are decided. The two pinned tests keep
> their ids and now crash the flush with a batch plugin that raises
> `RuntimeError`, which is still "a raised flush". Everything below about a
> raised flush is unchanged.

Two constraints make the obvious fixes wrong, both verified against source:

1. **The executor must not terminalize.** Writing `(FAILURE, UNROUTED)` at
   the flush raise site is exactly the pair the ADR-030 §E.3a restore
   reconcile matches (`engine/barrier_coordination.py::restore_from_journal`,
   via `find_failed_unrouted_terminal_token_ids`) — it RELEASES the token's
   BLOCKED journal rows at restore. For the END_OF_SOURCE sibling case
   (`test_aggregation_eof_flush_violation_leaves_genuinely_retryable_tokens`),
   which IS resumable, that release destroys the buffered work a resume
   depends on. The raise site cannot discriminate the two cases: both are
   "a raised flush" at the same site; the difference (source lifecycle,
   whether anyone can resume) is decided elsewhere and later.
2. **No terminal outcome value is honest.** `SUCCESS` and `FAILURE` claim a
   lifecycle answer the token never received; `TRANSIENT` claims the answer
   lives on another token/record, which is false. The token is genuinely
   undecided — what is missing is a way to record that the undecidedness is
   *permanent*.

The parent ticket's history also records the seam lesson: per-executor
outcome recording was implemented twice in one wave, diverged three ways
immediately, and let a third executor silently keep the defect. The fix
must therefore live at a single seam that already sees every run death,
not be choreographed per raise site.

## Decision

### 1. New non-terminal path: `TerminalPath.ABANDONED`

`(outcome=NULL, path=ABANDONED, completed=False)` — "abandoned, undecided."
The token never received a lifecycle answer, and the run that owned it
terminated in a state from which no resume can ever deliver one. Added to
`_NON_TERMINAL_PATHS` in `contracts/enums.py`; the ADR-019 mapping table
gains one non-terminal row:

| circumstance | `completed` | `outcome` | `path` | Predicate counter(s) | Resume re-derive? |
| --- | --- | --- | --- | --- | --- |
| Run died non-resumably with token undecided | `False` | `NULL` | `ABANDONED` | none (not a predicate input; no structural counter) | Never — a resume encountering it is an audit-integrity crash |

Field constraints (`contracts/audit.py::_TERMINAL_PAIR_FIELD_CONSTRAINTS`):
all discriminator columns forbidden. The abandonment reason travels in
`context_json` (run status stamped, the non-resumability arm that fired,
and the incomplete source states), not in discriminator columns — an
abandonment is not attributable to a sink, batch, or error site; tying it
to the flush error that happened to precede it would be inference the
producer cannot honestly declare. Note the deliberate asymmetry with the
`BUFFERED` sibling, which *requires* `batch_id`: an auditor asking "which
batch was this abandoned token buffered into?" answers it by joining the
token's own `(NULL, BUFFERED)` acceptance row on `token_id` — the
abandonment row never restates it (and some abandoned tokens, e.g.
mid-flight to a sink, have no batch at all).

`ABANDONED` is **not** a legal `RowResult`/`PendingOutcome` value
(`contracts/results.py`, `contracts/engine.py` keep their
`outcome=None ⇒ path=BUFFERED` guards): it is not a row-processing result
and never flows through the engine's result pipeline. Its counter-effect
entry (`engine/orchestrator/counter_classification.py`) has empty
increments and `forbidden_in_processing_results=True`, so an ABANDONED
record reaching the accumulator or the resume re-derivation crashes
loudly rather than counting as anything.

### 2. Run finalization atomically closes token and effect-operation debt

The single writer of `(NULL, ABANDONED)` is `complete_run`
(`core/landscape/run_lifecycle_repository.py`) — the §D run-finalization
verb every failure path already funnels through
(`engine/orchestrator/ceremony.py::emit_failed_ceremony` /
`emit_interrupted_ceremony` → `finalize_run` → `complete_run`). Within the
existing single write transaction, **after** the epoch fence and **after**
the terminal conditional UPDATE succeeds, when:

- the stamped status is `FAILED` or `INTERRUPTED` (never any success
  status — a success finalize with undecided tokens remains a quiescence /
  closure violation, not something to sweep under a rug), AND
- the run is **non-resumable**, determined on the same connection,

then every token of the run with no `completed=1` outcome row and no
existing `(NULL, ABANDONED)` row receives one `(NULL, ABANDONED)` record.
The same already-computed non-resumability decision also fails every
effect-linked `operations` row still in `open`. The operation transition is
`open → failed` with the run-finalization timestamp, a non-negative elapsed
duration, and the fixed audit-safe message `run finalized as non-resumable
before sink effect completed`. It does not expose plugin errors, payloads,
targets, or credentials. `completed`, `failed`, and `pending` operations are
immutable, and effect-less legacy/source operations are outside this sweep.

The two sweeps are independent: zero undecided tokens does not suppress the
operation sweep, and zero open effect operations does not suppress token
abandonment. `RunLifecycleRepository` computes the structural
non-resumability predicate once, then composes both repository primitives in
the terminal transaction. `OperationRepository`'s primitive accepts the
caller's connection and never opens or commits its own transaction. Any
failure in either sweep rolls back the terminal stamp and the other sweep.
Idempotency has two layers: the terminal UPDATE's already-terminal refusal
is the single-winner gate on every ordinary path, and the WHERE exclusion
makes the sweep a no-op on the one documented re-finalize path
(terminal → `update_run_status(RUNNING)` → re-complete).

**The sweep runs only on the FENCED finalize arm** (`token is not None`).
Token-less `complete_run` callers — the web orphan reaper
(`web/app.py::_finalize_orphaned_landscape_runs`), acceptance harnesses,
direct repository callers — run on a plain write connection with no epoch
fence, and an unfenced sweep could abandon tokens of a run a live leader
is still driving (a reaper liveness misfire would otherwise escalate into
a permanent decided∧abandoned accounting contradiction). Those paths
deliberately **under-abandon**: their runs keep `closure='open'`. If the
reaper should ever abandon, the path forward is giving it a fenced
takeover, not unfencing the sweep.

**Why inside the transaction, after the stamp:** abandonment becomes true
at the instant the run is irrevocably dead. Written before the stamp, a
deposed leader's fence refusal (or a multi-worker takeover of a
RUNNING-stale run) leaves false "nothing will decide me" records on tokens
another leader is still driving. Written after, the run is
immutable-terminal (`complete_run`'s already-terminal backstop) and the
non-resumability facts are frozen post-mortem, so the record is
permanently true. A sweep failure rolls back the whole finalize — the run
stays RUNNING-stale (an understood, liveness-recoverable state) rather
than stamping a terminal status over an audit trail the recorder could not
make consistent, consistent with the existing quiescence-refusal
precedent.

### 3. The non-resumability predicate mirrors the resume gates, arm for arm

The sweep fires iff a hypothetical future resume would be refused. Three
arms, each the mirror of an existing structural refusal in
`engine/orchestrator/resume.py`:

| Sweep arm | Mirrored refusal |
| --- | --- |
| No checkpoint rows exist for the run | `get_resume_point` → no resume point / `EmptyResumeStateError` |
| No `run_sources` records exist | `EmptyResumeStateError` (resume.py:734) |
| Any `run_sources.lifecycle_state` outside the source-complete set | `IncompleteSourceResumeError` (resume.py:742) |

The source-complete set — then the private
`_SOURCE_COMPLETE_LIFECYCLE_STATES` in `resume.py` — moves beside
`RunSourceLifecycleState` as a shared constant, imported by both consumers.
Since 0.8.21 it is `SOURCE_DELIVERS_NO_MORE_STATES` (`EXHAUSTED`,
`CUT_SHORT`): a source that was not read to its end delivers no more rows
either, so a resume may go on. Both
consumers point the same safety direction: the resume gate refuses when a
source is incomplete, the sweep abandons when the same refusal would fire;
a drift between them is the exact bug class the shared constant prevents.
(`NonResumableRunError` — the status-based refusal — needs no mirror: the
sweep runs only while stamping `FAILED`/`INTERRUPTED`, which are the
resumable statuses.)

When the run **is** resumable (sources complete, checkpoints exist), the
sweep does not fire and undecided tokens stay `BUFFERED` with
`closure='open'` — honest: recoverable-but-unrecovered. A resumable run
that is simply never resumed keeps that state forever, and that is the
truth.

Two review-verified notes on the arms (adversarial review, 2026-08-06):
the no-checkpoint arm is **near-vestigial in practice** — the engine
writes a sequence-0 run-start checkpoint for every checkpointing-enabled
run, so it fires only when checkpointing is disabled outright; the
source-lifecycle arm is the live discriminator between the pinned count
and END_OF_SOURCE cases (verified empirically: both crash with
`checkpoints=1`; only the lifecycle differs). And under PostgreSQL the
sweep's candidate SELECT takes `FOR UPDATE` row locks on the tokens rows:
every outcome write locks its token FK row first
(`lock_token_outcome_dependencies`), so the read-then-insert serializes
against a concurrent terminal write under READ COMMITTED instead of
racing into a decided∧abandoned contradiction. SQLite's single-writer
transaction gives the same guarantee and ignores `FOR UPDATE` — which
also means the SQLite test suite cannot exercise this mitigation: the
PostgreSQL claim currently rests on the FK lock-ordering argument alone,
and therefore cannot establish the PostgreSQL protocol. PostgreSQL 16 race
tests now pin both winners with independent connections: finalization first
causes the late decided writer to refuse the already-ABANDONED token, while a
decided writer first causes finalization to re-read after its token-lock wait
and omit ABANDONED. The finalizer deliberately uses two statements under READ
COMMITTED (lock all run tokens, then classify from a fresh snapshot); combining
`NOT EXISTS` and `FOR UPDATE` in one statement retained a pre-wait snapshot and
was proven unsafe. Local PostgreSQL is implementation support, not evidence of
the AWS deployment boundary.

### 3a. Amendment (2026-08-25, unified-lineage WS5): the group-satisfiability arm is deliberately NOT mirrored

The unified-lineage campaign added a fourth structural resume refusal:
`check_group_satisfiability_resumable` (`core/checkpoint/recovery.py`),
enforced by `resume()` as `GroupUnsatisfiableResumeError` — a minted member
of a bound group that is terminal without arriving at its closer and
without a `group_losses` record can never settle, so the roster can never
close (spec 2026-08-21-barrier-scopes-full-nesting-spec §8).

This arm intentionally breaks the "sweep fires iff a hypothetical resume
would be refused" symmetry. The three original arms describe *ordinary
operational states* (no checkpoint, no sources, incomplete lifecycle) —
honest run-death shapes the sweep may tidy into `ABANDONED`. A
group-unsatisfiable state is different in kind: after WS3, loss staging
rides the settling disposition's own transaction (the claim's
`take_claim_group_losses`, the empty flush's `complete_barrier`, or the
escalation adoption write), so terminal-without-settlement is reachable
only through an audit-integrity anomaly or the retired bypass class.
Sweeping such a run's tokens to `(NULL, ABANDONED)` would launder
an integrity anomaly into a routine closure and destroy the investigation
signal the fail-closed refusal exists to preserve. Such runs therefore
keep `closure='open'` and the refusal names closer, group, and member.

If a legitimate operational path to terminal-without-settlement is ever
found, revisit this asymmetry rather than working around the refusal.

### 4. Accounting: `abandoned` tokens and `closure='abandoned'`

`web/execution/accounting.py` splits the undecided set:

- **decided** — has a `completed=1` outcome row (unchanged);
- **abandoned** — undecided, with a `(NULL, ABANDONED)` row; reported as
  `tokens.abandoned`, excluded from `tokens.pending` and from
  `integrity.missing_terminal_outcomes`;
- **pending** — undecided and unexplained (unchanged semantics, now
  net of abandoned).

`integrity.closure` gains the value `'abandoned'`: every emitted token is
either decided or explicitly abandoned, none unexplained. `'closed'`
continues to require zero abandoned; `'open'` means unexplained undecided
tokens remain. A token that is both decided AND abandoned is an audit
contradiction: accounting raises, alongside the existing
duplicate-terminal-outcomes raise.

### 5. Non-goals

- **No executor-site writes.** The aggregation flush raise sites remain
  recording-free; the scope boundary in
  `test_contract_violation_token_outcomes.py` stands.
- **No journal mutation.** BLOCKED `token_work_items` rows of an abandoned
  run are left intact (mirroring "FAILED/INTERRUPTED leave the journal for
  resume"); no resume can ever adopt them because the resume gates refuse
  the run first. The §E.3a reconcile is untouched — it continues to match
  only `completed=1` `(FAILURE, UNROUTED)` rows, which a `completed=0`
  ABANDONED record can never satisfy. **Named invariant for future
  auditors:** an abandoned run therefore carries a permanent, deliberate
  cross-table tension — the journal says work is pending, the outcomes say
  nothing will ever do it. The outcomes row is the honest record; the
  journal rows are dead weight a non-resumable run can never replay. Do
  not "fix" this by releasing them: release is a scheduler mutation on a
  dead run with no consumer, and the §E.3a family's release semantics are
  reserved for decided-terminal tokens.
- **The seam-wide "explicit fate decision at every contract-violation
  raise site" refactor** (the architecture reviewer's wider point on
  `elspeth-b4254f9a01`) is not attempted here. This ADR closes the
  contract gap and installs the one fate decider that requires no per-site
  choreography; requiring every raise site to declare
  terminal / abandoned / resumable is a separate, larger decision.

## Behavior Change Notice (operator-visible)

> ⚠ **Interrupting a run mid-load (Ctrl-C / graceful shutdown while a
> source is still `loading`) now permanently abandons its buffered
> tokens.** The interrupted ceremony finalizes through the fenced arm, the
> sources never reached a complete lifecycle state, so the sweep records
> `(NULL, ABANDONED)` and accounting reports `closure='abandoned'` instead
> of the old open-forever `pending`. This is the honest record — such a
> run was never resumable (`IncompleteSourceResumeError`) — but operators
> who read `closure='open'` as "maybe recoverable" should note the
> distinction is now explicit. Runs interrupted **after** source
> completion are untouched: still `closure='open'`, still resumable.
>
> Runs finalized by the **web orphan reaper** (token-less INTERRUPTED
> stamps over RUNNING-stale runs) are NOT swept and keep `closure='open'`
> — see §2's fenced-arm rule.

## Consequences

### Positive

- The pinned contradiction is gone: a finished, non-resumable run explains
  every token. `closure='open'` now always means "a resume could still
  decide these" or "audit is genuinely incomplete" — never "stranded
  forever but pretending otherwise."
- One producer site, zero new choreography: every existing failure path
  (run crash, resume crash, leader-drain failure, interruption) inherits
  the fate decision through `complete_run`.
- The abandonment class is closed generically, not per-executor: any
  future stranding shape (e.g. the unexecuted-expand sibling class noted
  on the parent ticket) that leaves undecided tokens on a non-resumable
  dead run is swept by the same decision.
- Fail-closed belts on every "impossible" path: resume re-derivation and
  the accumulator crash on ABANDONED records; accounting crashes on
  decided∧abandoned.

### Negative

- `complete_run`'s terminal transaction grows token-lock/classification reads,
  an effect-operation lock/update pass, and up to N token INSERTs on the
  fenced FAILED/INTERRUPTED arm — one recorder call per
  undecided token, so N is unbounded in principle (a very large buffered
  run holds the write lock for N round-trips, and a mid-sweep failure
  rolls back the stamp, leaving the run RUNNING-stale). Accepted for now:
  N is the buffered-batch scale in practice, the sweep runs once per run
  death, and per-row recorder calls keep the Tier-1 pair validation.
  A batched insert that preserves the validation is the escape hatch if
  this ever bites.
- A hard crash (kill -9) still leaves `closure='open'` with no
  abandonment records — no finalize, no sweep. That is the pre-existing
  crashed-process story (RUNNING-stale, liveness), not changed here.
- Consumers of the accounting wire shape see two additions
  (`tokens.abandoned`, `closure='abandoned'`). Additive; frontend types
  updated in lockstep.

### Neutral

- The DB schema is unchanged (new enum *value* in an existing `String`
  column; no migration, no DB wipe — pre-ADR-038 rows never carry the
  value).
- `rows_buffered` and all public counters are untouched; ABANDONED has no
  counter. Operator visibility comes from accounting, which derives from
  `token_outcomes` directly.

## Alternatives Considered

### 1. Terminalize at the flush raise site (the retracted fix)

Rejected — see Context. `(FAILURE, UNROUTED)` is the §E.3a release
trigger; the raise site cannot discriminate resumable from stranded.
Recorded here because it was recommended once and retracted on
`elspeth-b4254f9a01`; do not resurrect it.

### 2. Executor-site ABANDONED write, discriminated by source lifecycle

The flush site could read `run_sources` and write ABANDONED only when a
source is incomplete. Rejected: resurrects the per-executor recording seam
the parent ticket's history indicts (three divergences in one wave), fixes
only aggregation (not the wider stranding class), and burdens an executor
with a run-level judgment ("will anyone ever resume?") it has no business
making mid-crash.

### 3. Derive abandonment lazily in accounting (no audit record)

`accounting` could report `closure='abandoned'` by joining run status ×
source lifecycle × pending tokens at read time. Rejected: the audit trail
itself would keep the contradiction, and the Auditability Standard is
explicit — the record, not an inference over it, is the evidence. The
producer (run finalization) *knows* the fate at a well-defined instant; it
must declare it.

### 4. A terminal `(FAILURE, ABANDONED)` pair instead of a non-terminal path

Rejected: `completed=True` asserts a lifecycle answer exists. It does not.
It would also make abandonment a predicate input (`rows_failed`),
silently flipping run-status semantics for runs that already carry their
own failure indicator, and would collide with the §E.3a-style "terminal
FAILURE means journal rows are releasable" assumption the restore paths
encode.

## Related Decisions

- **Amends:** ADR-019 (Two-Axis Terminal Model) — adds one non-terminal
  row to the mapping table; all other rows unchanged.
- **Amended by:** unified-lineage WS5 (2026-08-25) — group-satisfiability
  resume arm, deliberately unmirrored in the sweep (§3a).
- ADR-030 (Multi-Worker Deployment Shape) — §D finalization transaction is
  the sweep's home; §E.3a reconcile semantics are deliberately untouched.
- ADR-029 (Journal is Barrier-Buffer Truth) — journal rows of abandoned
  runs are left intact.
- legacy issue tracker `elspeth-b4254f9a01` (this gap), `elspeth-82d4c5146c` (parent;
  row-level half fixed as `3cb883229`).

## Implementation Notes

Surface, in dependency order (parity-swept against every consumer of
`(None, BUFFERED)`):

1. `contracts/enums.py` — `TerminalPath.ABANDONED`; `_NON_TERMINAL_PATHS`
   gains it (import-time partition assertions self-verify).
2. `contracts/audit.py` — `TokenOutcomeRecord.__post_init__` and
   `validate_token_outcome_persisted_fields`: `completed=False` admits
   `{BUFFERED, ABANDONED}`; `_TERMINAL_PAIR_FIELD_CONSTRAINTS` gains
   `(None, ABANDONED)` with all discriminators forbidden.
3. `contracts/lifecycle.py` (or wherever `RunSourceLifecycleState` lives) —
   the source-complete set moves in from `resume.py` (now
   `SOURCE_DELIVERS_NO_MORE_STATES`).
4. `engine/orchestrator/counter_classification.py` — `(None, ABANDONED)`
   entry: `increments=()`, `forbidden_in_processing_results=True`;
   non-terminal lockstep assertion updated.
5. `engine/orchestrator/run_status.py` — resume re-derivation raises
   `AuditIntegrityError` on `(None, ABANDONED)` (a resume is running over
   a run the audit says can never resume).
6. `core/landscape/run_lifecycle_repository.py` — both sweeps inside
   `_complete_run_in`, gated on FAILED/INTERRUPTED + one evaluation of the
   three-arm predicate; token writes go through the same persisted-field
   validation as `record_token_outcome` (identical Tier-1 checks, same
   connection).
7. `core/landscape/execution/operations.py` — caller-owned primitive for
   `open` effect-linked operation failure; no independent transaction.
8. `web/execution/accounting.py` — abandoned split, closure value,
   decided∧abandoned raise; frontend type union updated in lockstep.
9. Tests — contracts pair tests; repository sweep tests (fires /
   resumable-no-op / idempotent / SUCCESS-never); the two pinned
   aggregation tests updated (count case now abandoned + `closure='abandoned'`,
   EOF case byte-identical assertions); module docstring scope boundary
   updated to name this ADR.
