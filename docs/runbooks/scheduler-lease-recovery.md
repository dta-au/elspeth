# Runbook: Scheduler Lease Recovery

Diagnose and recover from durable-scheduler lease and run-coordination
incidents in the ELSPETH token scheduler (ADR-026 durable scheduler; ADR-030
multi-worker deployment shape).

Current for 0.8.22. This runbook assumes familiarity with the
[Landscape schema](../architecture/landscape.md) — in particular the
`token_work_items` table and, for N>1 deployments, the `run_coordination`,
`run_workers`, and `run_coordination_events` coordination tables — and with
[Resume Failed Run](resume-failed-run.md).

This runbook covers both deployment shapes. A single-worker (N=1) run is the
**degenerate case of the same protocol**: it still creates a `run_coordination`
seat at epoch 1 and registers its origin process as the leader, so the
diagnostics below apply unchanged. Steps 1–8 are the single-worker procedure;
the multi-worker layer (topology, dead-leader takeover, the wedged-incumbent
SIGKILL step, follower lifecycle) is added in the sections after Step 8, and
the operator-guidance section at the end gives the sizing and deployment rules
for N>1.

---

## When To Use

- A worker process crashed mid-run and you suspect work items are stuck `leased`.
- The drain loop logs `Scheduler has N in-memory continuations ... but no READY work item could be claimed` — a Tier-1 SCREAM invariant.
- The drain loop raises `Work queue exceeded 100000 iterations and its remaining work is not going down. Possible infinite loop in pipeline.`
- A CAS write raises `AuditIntegrityError` referencing `expected_lease_owner` mismatch.
- A run is `running` but no progress visible in `node_states` for several minutes.
- The audit trail shows token `attempt` counts climbing without corresponding application-level retries — you suspect lease expiry churn.

For N>1 deployments, additionally:

- A run is `running` but its leader seat has expired — the leader process died, was SIGSTOPped, OS-wedged, or locked out of the DB (the previously-wedged "RUNNING with a dead leader" state, now recoverable).
- `elspeth resume` reports a wait for the SQLite write lock. A writer may be holding an open transaction.
- `elspeth join` raises `JoinRefusedError` — admission was refused (run terminal, single worker required, config-hash mismatch, no live leader, or a filesystem-writability preflight failure).
- A follower exits with `RunWorkerEvictedError` or `FollowerSeatDeadError`.
- The coordination ledger shows `fence_refusal` / `leadership_lost` events, or `heartbeat_degraded` events.

---

## Mental Model

`token_work_items` is the durable unit of work; the scheduler row is the
authoritative resume target, not in-memory state. Each row goes through a
finite lifecycle:

```
ready → leased → blocked | pending_sink | terminal | failed
```

A worker takes a row out of `ready` by calling `claim_ready`, which atomically
sets `status='leased'`, `lease_owner=<worker:run_id:uuid>`, and
`lease_expires_at = now + lease_seconds`. The lease is the worker's exclusive
claim on the row. When a worker settles a claimed row, it supplies
`expected_lease_owner`. A missing row raises `SchedulerLeaseLostError`;
a different owner or unexpected state raises `AuditIntegrityError`.

> **Note on `available_at` (not a `waiting` state).** Delayed retries are
> driven by `available_at` on the work-item row, not by a separate `waiting`
> status. There is no `waiting`/`mark_waiting` state in the scheduler
> contract (`contracts/scheduler.py`) — earlier ADR-026 prose and earlier
> versions of this runbook named one in error (reconciled by ADR-030).

### Two-level liveness (the N>1 layer)

Multi-worker recovery turns on **two deadlines** with distinct
meanings:

- **Item lease** (`token_work_items.lease_expires_at`) — "is this *claim*
  making progress?" Expiry means the lease may be reapable.
- **Run heartbeat** (`run_coordination.leader_heartbeat_expires_at` for the
  leader; `run_workers.heartbeat_expires_at` for each worker) — "is this
  *process* alive?" Each worker runs a dedicated heartbeat thread on its own
  DB connection.

A dead worker is one whose **run heartbeat** has expired. A worker stuck in a
long LLM call is *slow*, not dead: its item lease may expire while its run
heartbeat stays live. While the owner has not left the run,
`recover_expired_leases` therefore reaps an expired item lease only when
**both signals are stale** — the lease has expired **and** the owner's
`run_workers` row is absent, or `active` but heartbeat-expired past a grace
window — **or** the lease has been expired longer than the hard stall budget
of `600s` (2 × the 300s item lease) plus the longest time that a transform of
the pipeline states for one row (`engine/item_stall.py`). An LLM transform
states at least 3600 s. The stall-budget arm covers the
heartbeat-thread-alive-but-drain-wedged pathology and writes a `worker_stalled`
coordination event in the same transaction as the attempt rotation, so the
rotation is reconstructable from the ledger.

A worker that has **left the run** (`run_workers.status` is `departed` or
`evicted`) never becomes active again and can no longer write to the audit
database, so its item
leases end with its membership, whatever time is left on them. A leader that
ends with an error departs together with its seat, and a resume that takes the
seat of a dead leader evicts it. The first sweep of the next leader therefore
returns every row the former leader held, and a retry does not wait for them.

An output write that is not finished can only be finished with all of its rows.
If the registration of the worker that holds some of them is missing, a resume
waits at its start until the time of those leases has run out, and then goes
on with all rows. It logs this once, with the longest time it can take:

```text
The resume waits for rows of a worker that has ended, because an output write needs all of its rows. It waits for at most 240 s.
```

A stop request ends this wait. The rows that a joined worker processes neither
start nor extend it.

The write itself has a lease too, and it ends by its time only. When the writer
ended inside the write, the resume takes the rows at once and then waits for
that lease, up to five minutes. It logs this once as well, and a stop request
ends this wait too:

```text
The run waits for at most 285 s for an output write that a worker which may have ended still holds.
```

In N>1, `recover_expired_leases` is **leader-only and epoch-fenced**
(`scheduler/leases.py`, reached through the `scheduler_repository.py`
facade): only the elected leader reaps, which gives
every attempt rotation a single attributable author and avoids an
O(workers²) sweep storm.

#### Long plugin calls and the external replay boundary

The hard stall budget is an intentional takeover boundary, even when the old
worker's process heartbeat remains live. It covers the longest call that the
transforms state, so only a call that outlasts its own statement reaches it.
At the end of input the leader waits as long as a live worker holds a row, and
logs `The run waits for other workers that still process rows` every 15
minutes. Stop such a worker only if it hangs; its rows then go to another one.
If a synchronous transform call is still running when the leader rotates its item, a replacement worker may run
the same logical transform attempt. When the old call later returns or raises,
the drain performs a post-call item heartbeat: the missing/reassigned attempt
records `lease_lost` and the old worker abandons both its result and scheduler
disposition. Exactly one claimant can therefore commit the internal
`mark_*` transition.

That fence does not transact with work the plugin already performed outside
the Landscape database. `IO_WRITE` and `EXTERNAL_CALL` transforms are
**at-least-once across item takeover**: one rotation can produce one call from
the old claimant and one replay by its replacement, and repeated stalls can
produce further attempts. Such plugins must use a provider/application
idempotency key, reconcile an already-applied effect, or move publication to a
supported durable sink-effect boundary. `worker_stalled` plus `lease_lost`
explains the internal winner/loser sequence; neither event proves that an
external effect happened only once.

**Two design notes that bite operators in incidents:**

- Recovery increments `attempt` for a transform lease and preserves it for
  a pending sink write. A row at
  `attempt = 4` does **not** mean four application-level retries — it
  could be one application call plus three lease-expiry rotations. The
  `node_states` table records each application attempt separately under
  its own `attempt`; cross-reference both tables before concluding the
  pipeline is unstable.
- `lease_owner IS NULL` while `status='leased'` is a wedge state the
  recovery sweep tolerates (so it can recover), but the schema's
  `ck_token_work_items_lease_owner_required_when_leased` CHECK
  constraint requires a non-empty owner. Treat a violation as Tier-1
  evidence corruption.

---

## Inputs

- Path to the Landscape SQLite database (typically `runs/audit.db`).
- The `run_id` of the affected run.
- The item lease window (300 seconds in `engine/processor.py`, set by
  `RowProcessor`, not a pipeline setting).
- For N>1: the settings file the leader was started with (required by
  `elspeth join` to compute the matching `config_hash`).

For the queries below, replace `<RUN_ID>` and `<DB>` with concrete values.

---

## Step 1: Confirm the run is actually stuck

A "stuck" pipeline is sometimes just a slow LLM call inside the lease window.
Confirm the run has no live progress before invoking recovery.

```bash
sqlite3 <DB> "
  SELECT MAX(started_at) AS last_node_state
  FROM node_states
  WHERE run_id = '<RUN_ID>';
"

sqlite3 <DB> "
  SELECT MAX(updated_at) AS last_work_item_update
  FROM token_work_items
  WHERE run_id = '<RUN_ID>';
"
```

If `last_node_state` and `last_work_item_update` are within the last lease
window (e.g. 5 minutes for the default), the run has had recent activity.
Repeat the checks to see whether it is progressing.

> **N>1:** check the coordination heartbeats (see the *Inspect coordination
> state* section below). A worker can renew its heartbeat while its work
> item is stalled.

---

## Step 2: Inspect work-item state distribution

```bash
sqlite3 <DB> "
  SELECT status, COUNT(*) AS n
  FROM token_work_items
  WHERE run_id = '<RUN_ID>'
  GROUP BY status
  ORDER BY n DESC;
"
```

Expected distributions:

| State | Interpretation |
|-------|----------------|
| Mostly `terminal` / `failed` | Run is finishing or finished. Check `runs.status`. |
| Mix of `ready`, `leased`, `terminal` | Run is in flight. Check Step 3 for lease ages. |
| Many `blocked` | Check `barrier_key` for outstanding barrier groups. |
| `leased` rows with old `updated_at` | Check lease and owner liveness in Step 3. |
| Rows with a future `available_at` | Delayed retries scheduled; not stuck. |

---

## Step 3: Identify expired leases

```bash
sqlite3 <DB> "
  SELECT
    work_item_id,
    token_id,
    node_id,
    attempt,
    lease_owner,
    lease_expires_at,
    updated_at
  FROM token_work_items
  WHERE run_id = '<RUN_ID>'
    AND status = 'leased'
    AND julianday(lease_expires_at) < julianday('now')
  ORDER BY lease_expires_at;
"
```

The leader skips its own leases. Other rows returned are candidates for
`recover_expired_leases`, as is any
`leased` row whose owner is `departed` or `evicted` in `run_workers`. Note the
`lease_owner` values — an expired item lease alone does not establish
that its worker died. **At N>1,
multiple `lease_owner` values are normal** (each follower has its own
identity); the question is whether each owner's *run heartbeat* is live — see
the next section.

**Wedge-state check** — `lease_owner IS NULL` while `status='leased'` is a
Tier-1 invariant violation:

```bash
sqlite3 <DB> "
  SELECT work_item_id, status, lease_owner, updated_at
  FROM token_work_items
  WHERE run_id = '<RUN_ID>'
    AND status = 'leased'
    AND (lease_owner IS NULL OR lease_owner = '');
"
```

Any row returned should be reported to the data-integrity team — the schema
check constraint is supposed to make this unreachable on writes. Capture the
row and `updated_at` before doing anything else; recovery rewrites these
fields.

---

## Step 4: Recover stuck leases by restarting the run

The supported recovery path is `elspeth resume`. The resume command starts
a fresh leader `RowProcessor`. While it takes the rows that wait for an output,
it calls `recover_expired_leases` before the first row, at most every five
seconds, and once more when no row is left. Every lease of an evicted or
departed worker, and expired leases of dead workers (or past the stall budget),
are reaped automatically.

```bash
elspeth resume <RUN_ID>          # Dry run — check resume readiness
elspeth resume <RUN_ID> --execute
```

Do **not** manually `UPDATE token_work_items SET status='ready'` to clear
stuck leases. That bypasses the `attempt` rotation, which means the next
worker's `node_states` rows collide with the dead worker's prior entries
under the same `(token_id, node_id, attempt)` audit identity. The audit
trail loses the ability to distinguish the dead attempt from the recovered
one — Tier-1 evidence corruption.

With a live leader, let its sweeps recover eligible peer leases. Without a
leader, expiry alone cannot recover a row. Check [resume eligibility](resume-failed-run.md)
before taking over.

---

## Step 5: SCREAM — "in-memory continuations but no READY work item"

The drain loop raises:

```
OrchestrationInvariantError: Scheduler has <N> in-memory continuations
for run '<RUN_ID>' but no READY work item could be claimed. Stranded: <items>. Active journal work: <work>.
```

This is a Tier-1 SCREAM (the drain loop in `engine/scheduler_drain.py`). It means the
worker's in-memory `pending_items` cache references work the scheduler row
does not know about, or that this worker failed itself. A row that another
worker claimed is no cause, also when that worker failed it: the leader takes
such a row back at the end of its input. Causes:

- A code path enqueued a `WorkItem` in memory without writing the durable
  row first (engine bug — file P0).
- The database was rewound or restored to a snapshot that predates the
  in-memory state.
- The in-memory state was carried across a database swap.

**Do not** restart the worker and hope. Keep the worker's stderr in restricted
storage. Set `EVIDENCE_DIR` to an approved private directory and capture work
status and the latest transitions there. These queries omit row content.
Share row data only through a channel approved for it.

```bash
(
  set -eu
  umask 077
  evidence=$(mktemp -d "${EVIDENCE_DIR:?}/scheduler.XXXXXXXX")
  sqlite3 -readonly -header -csv "<DB>" "
    SELECT work_item_id, token_id, row_id, node_id, step_index, ingest_sequence,
           status, attempt, lease_owner, lease_expires_at, available_at,
           barrier_key, pending_sink_name, updated_at
    FROM token_work_items WHERE run_id = '<RUN_ID>'
    ORDER BY ingest_sequence, step_index;
  " > "$evidence/work.csv"
  sqlite3 -readonly -header -csv "<DB>" "
    SELECT seq, work_item_id, event_type, from_status, to_status, recorded_at
    FROM scheduler_events WHERE run_id = '<RUN_ID>' ORDER BY seq DESC LIMIT 20;
  " > "$evidence/transitions.csv"
  printf 'Evidence directory: %s\n' "$evidence"
)
```

Escalate per your team's Tier-1 incident process. The run is unsafe to
resume until the divergence is explained.

---

## Step 6: Drain loop hit `MAX_WORK_QUEUE_ITERATIONS`

```
RuntimeError: Work queue exceeded 100000 iterations and its remaining work is not going down. Possible infinite loop in pipeline.
```

This is `engine/scheduler_drain.py` (`MAX_WORK_QUEUE_ITERATIONS = 100_000`).
The size of a run never causes it: a drain that claims more items than this
continues as long as the work left in the journal goes down between two
checks. The recovery of pending sinks has the same guard and says
`Pending-sink recovery exceeded ...`. The error indicates either:

- A work item that keeps returning to its own or an earlier position in the
  pipeline after each claim, or
- A sink handoff that keeps returning to `pending_sink`.

Both point to an engine fault. Whether the run can go on depends on where it
stopped. After a stop while a source was still being read, `elspeth resume`
refuses the run: start a fresh run. After a stop during a resume, run
`elspeth resume` again once the cause is fixed.

Diagnosis queries:

```bash
sqlite3 <DB> "
  SELECT status, node_id, step_index, COUNT(*) AS n, MAX(attempt) AS attempts
  FROM token_work_items
  WHERE run_id = '<RUN_ID>'
    AND status IN ('ready', 'leased', 'pending_sink')
  GROUP BY status, node_id, step_index;
"
```

The items that remain show where the work comes back. Capture them for the
position with the most items:

```bash
sqlite3 <DB> "
  SELECT work_item_id, token_id, node_id, step_index, status, attempt
  FROM token_work_items
  WHERE run_id = '<RUN_ID>'
    AND status IN ('ready', 'leased', 'pending_sink')
  ORDER BY step_index, token_id;
"
```

Do not restart the run blindly. The guard exists precisely to
prevent silent runaway resource consumption; treat the error as evidence,
not as a transient to retry.

---

## Step 7: Distinguishing lease expiry from application retries

`token_work_items.attempt` advances on every lease-expiry recovery
(except `pending_sink`, which preserves it). `node_states.attempt`
advances on every application-level retry. They are not the same axis.

To see what the row's application history actually looked like:

```bash
sqlite3 <DB> "
  SELECT token_id, node_id, attempt, status, started_at, completed_at, error_json
  FROM node_states
  WHERE run_id = '<RUN_ID>'
    AND token_id = '<TOKEN_ID>'
  ORDER BY started_at;
"
```

Do not subtract these counters to count worker deaths. Check `scheduler_events`
for `recover_expired_lease` and `resume_requeue_failed` for that token and node.

> **N>1:** a stall-budget rotation for a live owner writes
> a `worker_stalled` event naming the reaped owner — cross-reference the
> coordination ledger (next section) to attribute the rotation to a specific
> worker rather than guessing.

---

## Step 8: Escalation criteria

Escalate to the platform / data-integrity team if any of:

- Step 3 returned wedge rows (`lease_owner IS NULL` with `status='leased'`).
- Step 5 fired (SCREAM invariant).
- Step 6 fired and the cause is not an obvious plugin bug.
- `recover_expired_leases` returns 0 for a run that visibly has expired
  peer leases whose owner has departed, been evicted or remained past
  heartbeat expiry plus the 80-second grace period.
- Any `AuditIntegrityError` raised by a CAS-gated state transition
  (`mark_terminal`, `mark_pending_sink`, `mark_blocked`, `mark_failed`) —
  this is Tier-1 evidence integrity and must be triaged before the next
  resume.

For N>1 deployments, additionally escalate if:

- `leadership_lost` / `fence_refusal` events appear in a *storm* (many
  in a short window) —
  this suggests two processes both believe they lead, or a stale generation
  token is being driven repeatedly.
- The write lock is still held after the confirmed holder exits, or you
  cannot identify the holder. Re-read the roster before retrying.
- More than one **live, non-terminal `BUFFERED`** `token_outcomes` row exists
  for a single token — restore raises a loud Tier-1 diagnostic on this. It
  indicates a double-adoption that the barrier-adoption CAS is supposed to
  make structurally impossible (ADR-030 §C.4 row 6a). Diagnostic:

  ```bash
  sqlite3 <DB> "
    SELECT token_id, COUNT(*) AS n
    FROM token_outcomes
    WHERE run_id = '<RUN_ID>'
      AND path = 'buffered'
      AND completed = 0
    GROUP BY token_id
    HAVING n > 1;
  "
  ```

Capture for escalation: the run_id, the full output of Steps 2–4, the
worker's stderr from the time of the incident, the `run_coordination_events`
ledger for the run, and the audit DB at incident time (do not let it be
overwritten by a fresh resume).

---

## Multi-worker (N>1) recovery

The sections below are the N>1 layer. They build on Steps 1–8: confirm the
run is stuck and inspect the work-item distribution first, then use the
coordination tables to decide *which* recovery the situation calls for.

### Topology and identity

This procedure covers **one host, one WAL SQLite audit DB, and a
pack of cooperating OS processes** (ADR-030 D1/D2): exactly one
**epoch-fenced leader** plus N−1 **claim-only followers**. The leader owns
everything that lives in a single process's memory today — source ingest,
checkpoint sequencing, the barrier plane (executors, trigger evaluation,
`complete_barrier`), the end-of-input flush, the sink-write phase, PENDING_SINK
terminalization, the recovery sweep, and run finalization. Followers do
exactly the expensive parallelizable thing — claim READY items and run their
transforms (the LLM calls) — and nothing else. Followers never ingest, write
checkpoints, evaluate barriers, write sinks, or finalize.

Each worker's identity is `worker:{run_id}:{uuid4().hex}`, minted at
registration and used directly as the scheduler `lease_owner` string
(`follower.py`). Identities are **single-use**: a `run_workers` row that
reaches `departed` or `evicted` never returns to `active`; a returning
process mints a fresh uuid and re-admits via `elspeth join` or `elspeth
resume`. This makes eviction a permanent fence with no re-admission race.

`elspeth run` and `elspeth resume` produce the **leader**; the new `elspeth
join <run_id>` produces a **follower**. There is no supervisor daemon —
workers are operator-spawned.

### Inspect coordination state

Three tables carry the run's coordination state (Landscape epoch 59):

**The leader seat (`run_coordination`)** — exactly one row per run. The seat
is **live** for admission if it has a leader and `leader_heartbeat_expires_at >= now`:

```bash
sqlite3 <DB> "
  SELECT
    leader_worker_id,
    leader_epoch,
    leader_heartbeat_expires_at,
    (leader_worker_id IS NOT NULL AND julianday(leader_heartbeat_expires_at) >= julianday('now')) AS seat_live,
    updated_at
  FROM run_coordination
  WHERE run_id = '<RUN_ID>';
"
```

`seat_live = 0` means the seat was released or expired. Check `runs.status`
before attempting takeover. A long LLM call alone need not expire the seat
because the heartbeat runs on a dedicated thread. `leader_epoch` is the monotonic fencing token; it bumps on
every leadership acquisition.

**The worker roster (`run_workers`)** — one row per worker that ever joined:

```bash
sqlite3 <DB> "
  SELECT
    worker_id, role, status,
    heartbeat_expires_at,
    (status = 'active' AND julianday(heartbeat_expires_at) >= julianday('now')) AS worker_live,
    pid, hostname,
    evicted_by_worker_id, evicted_at, departed_at
  FROM run_workers
  WHERE run_id = '<RUN_ID>'
  ORDER BY role, registered_at;
"
```

`pid` and `hostname` are **forensics** — they are the columns the
wedged-incumbent SIGKILL step reads (see below). `status` is `active`,
`departed` (clean exit), or `evicted` (CAS-evicted, e.g. a deposed leader or a
swept-out dead follower).

**The coordination ledger (`run_coordination_events`)** — an append-only
history. **Order it by `seq`, not `recorded_at`**: `recorded_at` can come
from either the database or the process clock and need not follow commit order; `seq` is the authoritative replay order.

```bash
sqlite3 <DB> "
  SELECT seq, event_type, worker_id, leader_epoch, recorded_at, context_json
  FROM run_coordination_events
  WHERE run_id = '<RUN_ID>'
  ORDER BY seq;
"
```

Event types: `worker_register`, `worker_depart`, `worker_evict`,
`worker_stalled`, `leader_acquire`, `leader_release`, `leadership_lost`,
`fence_refusal`, `heartbeat_degraded`, `finalize`, `resume_refused`,
`payload_missing`, `payload_damaged`. A clean takeover looks like
`leader_acquire` + `worker_evict` (of the deposed leader) at a bumped
`leader_epoch`. Successful heartbeats do **not** write events; only the
diagnostic ones (`heartbeat_degraded`, `worker_stalled`) and the state
transitions do.

### Dead-leader takeover (`elspeth resume`)

**Detection:** `run_coordination.leader_heartbeat_expires_at < now` (the
`seat_live = 0` query above), while `runs.status` is still `running`. This is
the previously-wedged state: before ADR-030 the resume entry guard refused
`RUNNING` unconditionally and the run was unrecoverable without manual
surgery. An expired seat permits takeover only if the run passes the other
[resume checks](resume-failed-run.md), including source completion.

**Procedure:**

```bash
elspeth resume <RUN_ID>          # Dry run — check admission before executing
elspeth resume <RUN_ID> --execute
```

**Run started by a web server:** while it is `running`, the web service
continues it by itself; start the web server again if none runs. `elspeth
resume --execute` refuses such a run with the reason
`run_owned_by_admitting_service` and writes nothing. The dry runs of `resume`
and `abandon` and the hint that a follower prints say the same. To take the run
over from the command line, stop Web recovery and
[check the abandonment preview](resume-failed-run.md#this-run-was-started-by-the-web-service-and-is-still-running-there)
before ending it:

```bash
elspeth abandon <RUN_ID> --execute   # Takes the expired seat; the run becomes interrupted
elspeth resume <RUN_ID> --execute
```

The first durable act of `resume()` is the seat-acquisition CAS
(`acquire_run_leadership`, `resume.py`), in one `BEGIN IMMEDIATE`
transaction:

- the seat CAS bumps `leader_epoch` and installs the new leader;
- the **deposed incumbent is evicted by identity** if its worker row is
  still active (`evicted_by_worker_id` set,
  `worker_evict` event), regardless of its own worker-row heartbeat. The
  expired seat is sufficient proof; there is no heartbeat predicate that could
  miss it (ADR-030 D3, §B.4);
- **followers are NOT bulk-evicted** at takeover. The new leader's housekeeping
  sweep evicts dead followers individually, under a grace period and a
  no-unexpired-leases precondition (see *Follower death* below).

After a successful takeover the ledger shows `leader_acquire` at the
incremented epoch and `worker_evict` if an active incumbent was displaced. The new leader then runs the existing resume
reconstruction (barrier restore from BLOCKED rows, checkpoint scalars, pending-sink
recovery) and continues the run.

**Followers during a leader death** idle and then exit; they **never
auto-promote** (ADR-030 D3). A follower that observes a dead seat finishes or
abandons its current item, takes no new claims, departs cleanly, and exits
with `FollowerSeatDeadError` (CLI exit code 2). In text mode the CLI consults the
shared resume gates and prints the suggested command: `elspeth resume
<run_id> --execute` when the run is resumable, `elspeth abandon` and then
`elspeth resume` for a run that a web server started, otherwise the refuse
reason and `elspeth abandon <run_id> --execute` (elspeth-5dd23f4df9 — a leader that dies
before every source is recorded as `exhausted` or `cut_short` leaves a run resume must refuse;
`abandon` takes the dead seat and finalizes it INTERRUPTED, recording the
undecided tokens ABANDONED per ADR-038). Takeover requires the full resume
reconstruction, which only `elspeth resume` performs.

**Racing resumes:** if two operators run `elspeth resume` against the same run
at once, exactly one wins the seat CAS. The loser gets
`NonResumableRunError("run leadership is held by …")` with **zero mutation** —
the rowcount-0 path commits nothing, closing the documented resume TOCTOU
(`resume.py`).

### Kill the wedged incumbent (`WriteLockHeldError` → SIGKILL → resume)

This is the central new step for N>1 and the reason a dead-leader run can
need operator intervention beyond a plain resume.

**The problem.** SQLite file locks live exactly as long as the holding
process — nothing times them out. A process frozen *inside* a `BEGIN
IMMEDIATE` transaction (SIGSTOPped, VM-paused, GC-wedged, debugger-attached)
holds the WAL write lock indefinitely and stalls **the entire pack** — every
peer heartbeat, every claim, **and the takeover CAS itself** (ADR-030 D5; the
design's §J risk 7). `elspeth resume` cannot simply take over, because its
first durable act is a write that the frozen holder is blocking.

**The signal.** During takeover, `elspeth resume` waits for the SQLite
write lock until it is released or the command is stopped. It logs the
wait again about once a minute. Stopping before takeover exits with code 3.
If a coordination write reaches its lock timeout, **`WriteLockHeldError`**
(`contracts/errors.py`) begins:

```
The audit database write lock prevented a coordination write for run '<RUN_ID>'.
```

The CLI lists registered worker candidates when available. The roster can be
stale or omit the holder. Verify the actual lock holder and its PID in the
correct host or container namespace before stopping it.

**Procedure:**

1. Read the roster from the error message if available, or directly:

   ```bash
   sqlite3 <DB> "
     SELECT worker_id, role, status, pid, hostname
     FROM run_workers
     WHERE run_id = '<RUN_ID>' AND status = 'active'
     ORDER BY role;
   "
   ```

2. **Confirm before you kill.** Verify the `hostname` is the local host and
   PID still belongs to the frozen writer holding the lock. A process
   waiting for the database may itself be blocked by that writer.

3. SIGKILL the frozen holder. SQLite releases its locks on process death:

   ```bash
   kill -9 <PID>
   ```

4. Let the waiting takeover proceed. If you stopped it, retry:

   ```bash
   elspeth resume <RUN_ID> --execute
   ```

If the holder cannot be confirmed or the wait persists after the process
exits, escalate per Step 8.

### Follower death

**Detection:** a `run_workers` row with `role='follower'`, `status='active'` and
`heartbeat_expires_at < now` (`worker_live = 0` in the roster query;
`run_coordination_repository.py` two-level liveness). A follower death triggers **no
run-level ceremony** — no resume, no takeover.

**What the leader does automatically.** The leader's housekeeping sweep evicts
the dead follower individually, in one CAS transaction, under the §C.2
predicate: the target must hold **no unexpired item leases** and must have been
heartbeat-stale past a grace window. The sweep then checks item leases separately. An
expired lease can be recovered even if another live lease prevented eviction. A follower that heartbeated in the meantime, or
still holds a live lease, is a benign skip (rowcount 0).

**Operator action: usually none.** The pack self-heals. You may optionally
re-attach capacity with `elspeth join` (a *new* worker under a fresh identity —
single-use identity means the dead row never returns).

**A row that a follower gave up.** A follower that ends on an error in a row
leaves the row's item `failed` with no outcome. At the end of its input the
leader waits until that worker has left the run, returns the row to the queue
(a `resume_requeue_failed` scheduler event) and processes it. The row may
therefore be processed again, with one more model call. An error that the row
raises in the leader as well ends the run. While that worker is still closing,
the leader waits and names it in the log now and then: `The run waits for … to
end: it stopped on a row and is still running.` The wait never ends the run.

**Distinguish the follower exits.** When a follower process itself exits,
read its exit code and the ledger:

- **Finalize-departure** — the run reached a terminal state and the follower
  departed cleanly: `run_workers.status='departed'`, `worker_depart` event,
  CLI **exit 0** (`cli.py`). Expected; no action.
- **Eviction while still RUNNING** — the follower was CAS-evicted mid-run:
  `RunWorkerEvictedError`, CLI **exit 3** (`cli.py`). The follower
  abandoned in-flight work without emitting (the lease-lost discipline). Its
  identity is spent; re-admit a fresh one if you want the capacity back.
- **An error in a row** — a step raised an unexpected error in the follower:
  CLI **exit 4**. The run goes on, and the leader processes the row (see "A row
  that a follower gave up" above). Read the follower's error: if its cause is in
  the pipeline and not in that machine, the leader meets it too.
- **Another leader** — an `elspeth resume` took the run over while the follower
  worked on a row: `RunTakenOverError`, CLI **exit 1**. The new leader
  processes the row. Re-attach with `elspeth join` if you want the capacity
  back.

(For completeness: `FollowerSeatDeadError` is **exit 2** — no live leader
seat while the run is still running, check resume eligibility; SIGINT is **exit 3**; a Tier-1
audit-integrity / framework error is **exit 4**.)

### Attach a follower (`elspeth join`)

> **Not yet met in 0.8.22.** A second worker can change which rows go into a
> group, their order, or which branches reach a merge first. `elspeth join`
> refuses runs with a count trigger (including a condition that reads
> `batch_count`), an aggregation or collector fed by a split, one aggregation
> feeding another, or a merge that can finish without all branches.
> It also refuses runs where a split, a fork or a step after a split,
> fork or group sends ordinary rows to a local CSV output with an
> observed or flexible schema, even in append mode.
> To use several workers, declare all the output fields in a fixed schema.
> See [which runs can take another
> worker](../guides/user-manual.md#adding-a-worker). Let the running worker finish
> alone. If it has stopped, use `elspeth resume <run_id> --settings <settings_file>` to check how to continue.

```bash
elspeth join <RUN_ID> --settings <SETTINGS_FILE>
```

A settings file is **required** (default `settings.yaml`): the joiner must
reproduce the same `config_hash` as the leader. Replay and verify runs use one worker. A joiner with a
different pipeline would disagree about the graph and barrier keys, so a
mismatch is refused.

After the filesystem preflight, join admission checks the run's canonical
version, graph readiness, and plugin implementation. The graph is ready once
some source of the run has left the `ready` lifecycle state: the leader seeds
every source as `ready`, registers every edge, and only then starts loading.
Before that point the join returns retryable `join_not_ready`; if the leader
seat remains expired through admission, the transaction returns its "no live
leader" refusal. If the leader heartbeats before admission, the
post-admission check still tests graph readiness and departs the follower on
refusal. Once the graph is ready, the recorded edge set must equal the
follower graph's edges by endpoints, label, and mode; any difference, or
different plugin implementation evidence, is refused. A stored source
lifecycle state outside the known set, or (once the graph is ready) source
rows that do not match the run's recorded source nodes, is an audit integrity
failure, not a refusal: the join stops with the fatal integrity error and the
run's Landscape records need investigation.

The atomic `BEGIN IMMEDIATE` admission transaction (ADR-030 D3, §B.1) checks
the authoritative preconditions and registers the follower only when all hold:

1. `runs.status = 'running'` (else `JoinRefusedError` — check resume
   eligibility for failed or interrupted runs);
2. the joiner's resolved settings hash equals `runs.config_hash` (else
   refused);
3. the leader seat is **live** (else "no live leader"; the dry run
   `elspeth resume <run-id>` says who continues the run and how to take it
   over: a running Web run is continued by its service). A follower
   must never be the first process on an abandoned run — barrier and ingest
   state need a leader. **Join and takeover are disjoint verbs.**

After every successful admission, the service re-checks the canonical version,
graph readiness, and plugin implementation after registration.
A refusal at that point records follower registration followed by departure if
the departure write succeeds. If the departure write fails, the refusal says
so; the follower row lapses at heartbeat expiry and is departed at finalize or
evicted by the liveness sweep. For other ordinary errors in these checks, the
`Join failed:` line names the error class and message, followed by any
departure failure on its own line. Tier-1 errors exit with code 4.

A **filesystem-writability preflight runs first** (before the registry is
touched): the follower verifies write access to the DB file, its directory,
and any `-wal`/`-shm` sidecars. A failure raises `JoinRefusedError` naming the
path and the required permission (`contracts/errors.py`,
`cli.py`). See the [shared group setup](#shared-group--group-writable-state-dir--database-family-mode)
below.

**Exit codes:** 0 = clean departure (the message names the terminal status
or says the run is no longer recorded); 1 = admission refusal, setup or
payload error, including `RunTakenOverError`; 2 = `FollowerSeatDeadError`
(check resume eligibility); 3 = `RunWorkerEvictedError` or SIGINT;
4 = Tier-1 or unexpected error (`cli.py`).

---

## Operator Guidance (multi-worker deployment)

These are the operator-facing requirements and sizing rules for N>1, matching
ADR-030 D6. They are **runbook-stated requirements, not probed invariants** —
the engine assumes them and will fail (sometimes loudly, sometimes as
`SQLITE_READONLY_CANTLOCK` mid-run) if they are not met.

### Lease sizing vs the heartbeat window

The run-liveness window must be sized against worst-case **write-lock
occupancy**, not against the longest LLM call (that is the whole point of the
separate heartbeat thread — a slow LLM call does not make a worker look dead).
The rule (`contracts/coordination.py`):

```
run_liveness_window  >=  4 × (run_heartbeat_seconds + busy_timeout)
                     =   4 × (15 s + 5 s)  =  80 s   (defaults)
```

- `run_heartbeat_seconds = 15` and `run_liveness_window = 80` are the defaults
  (engine parameters, not YAML settings).
- `busy_timeout` is the probe-pinned SQLite setting, **5000 ms**
  (`database.py`) — a polling retry with **no fairness guarantee**.
- The seat expires **80 s after the last renewal**. Takeover requires the
  deadline to have passed.

The **item lease** defaults are unchanged — **300 s lease / 60 s item
heartbeat**. Critically, under two-level liveness `scheduler_lease_seconds`
**stops being a correctness bound and becomes a hygiene bound**: a live worker
stuck in a long LLM call keeps its item via the registry even after the item
lease lapses, because its next `heartbeat_lease` CAS revives it. The hard
**stall budget** is 600 s (2 × the item lease) plus the longest time that a
transform of the pipeline states for one row (`engine/item_stall.py`) — past
it, even a registry-live follower's item can rotate with a `worker_stalled`
event. The leader skips its own leases.

### Worker count: recommended 2–8 (the write-lock convoy)

**Recommended N is 2–8** (ADR-030 Supported list). The audit DB is a
single-writer WAL file; concurrent writers serialize behind `busy_timeout`
**polling retry, with no fairness** (ADR-030 D5). The workload is
LLM-dominated (seconds per row, a handful of sub-millisecond writes per item),
so even ten workers produce only tens of writes per second — two orders of
magnitude under WAL's single-writer capacity. The constraint is **lock
occupancy and the absence of fairness**, not raw throughput.

The slice-1 contention measurements (design §H, §I):

- N=2: worst-case `BEGIN IMMEDIATE` wait ≈ **1.3 s**.
- N=3: ≈ **2.7 s** — about **55 % of the 5 s `busy_timeout`**.

The headroom shrinks with N, which is why 8 is the recommended ceiling. Above
it, a write-lock convoy can starve heartbeats toward false evictions
(mitigated by the occupancy-sized window and BUSY-tolerant heartbeats, but not
eliminated). `complete_barrier` stays a single atomic transaction by design
(atomicity *is* the invariant); its hold time scales with the barrier group
size, so very large barrier groups are the other thing to watch — keep group
sizes bounded relative to the measured hold time.

### Per-worker JSONL journal is forensic-only at N>1

With `dump_to_jsonl` enabled, SQLite defaults to `<db>.journal.jsonl` for
the leader and `<db>.journal.<uuid-hex>.jsonl` for each follower. An
explicit `dump_to_jsonl_path` overrides the worker suffix. PostgreSQL
requires an explicit path. Keep an inventory of all effective destinations
and [back them up with Landscape](backup-and-recovery.md#cli-change-journal-backup-and-restore).

At N>1, use the JSONL journal **only for forensic analysis**. Statement
timestamps cannot reconstruct the order in which processes committed.
Require single-worker provenance before using a journal as a backup.
At N=1, include the original destination when recovering a run so the
writer can finish delivering any pending batches. See the
[JSONL settings](../reference/configuration.md#jsonl-change-journal).

### Shared group + group-writable state dir + database-family mode

**Every pack member needs write access to the DB file, its directory, and the
`-wal`/`-shm` sidecars**. New database files start with mode `0600`; newly
created sidecars take the main database file's mode. When the web service and
CLI followers run as different accounts, both accounts use a shared group and
a group-writable state directory.

`elspeth join`'s filesystem preflight verifies these paths at admission and
refuses with `JoinRefusedError` naming the path and permission
(`contracts/errors.py`). Practical setup:

```bash
chgrp <shared-group> <state-dir> <state-dir>/audit.db    # shared group
chmod g+rw <state-dir>/audit.db                          # database mode for the shared group
chmod g+ws <state-dir>                                    # group-writable + setgid
# only when rate_limit.persistence_path is shared between different accounts,
# once the first process has created the file (and its folder, if that was missing):
chgrp <shared-group> <rate-limit-folder> <rate-limit-database>
chmod g+rw <rate-limit-database>
chmod g+ws <rate-limit-folder>
```

Run these commands while no process has the database open. If that is not
possible, apply `chgrp <shared-group>` and `chmod g+rw` to each existing
`audit.db-wal` and `audit.db-shm` file as well. Changing `audit.db` does not
change existing sidecars: they keep mode `0600` until they are recreated.
The `setgid` bit (`g+s`) makes newly created sidecar files inherit the
directory's group. No umask makes these databases writable for the group:
SQLite creates the optional cross-process rate-limit database without that
permission, so change its mode once it exists.
Verify the database and every existing sidecar. These steps cover SQLite only.
Run followers as the same account as the leader to use the registered payload
folder.
ELSPETH creates private files there and refuses a group-writable payload root.

### SQLCipher passphrase on every worker

SQLCipher is structurally SQLite (ADR-030; design §0). If the audit DB is
encrypted, **every follower must hold the passphrase**
(`cli.py`, ADR-030 D6). Without it the follower cannot open the DB
and fails immediately. Provision the passphrase to every pack member the same
way you provision it to the leader (e.g. the same Key Vault reference in each
worker's settings/environment).

### Shared clock

Every liveness and expiry decision is stamped and compared on the **Landscape
database's own clock**, never on a worker's process clock (ADR-047). Seat and item lease decisions use
`read_landscape_decision_time(conn)` after locking, with millisecond time on
SQLite and `clock_timestamp()` on PostgreSQL (`landscape/database_clock.py`). One database ⇒ one clock ⇒ those
comparisons are exact however the workers' own clocks are set.

**Container clock skew therefore cannot cause a false eviction or a mis-timed
barrier flush.** Until 0.8.0 each process stamped its own liveness timestamps
(ADR-030 D1), and this runbook required pack members to share a host clock
(ADR-030 D6). ADR-047 replaced that model: no process clock and no
caller-supplied `now` reaches the seat, so the requirement no longer governs
any liveness decision.

What skew still affects is **forensics, not correctness**. Some `run_coordination_events.recorded_at` values and
`sink_effect_attempts.started_at` use the process clock. For the coordination ledger that is already handled — order it by
`seq`, not `recorded_at`, as the ledger section above says.

**`sink_effect_attempts` has no such sequence column.** Its primary key is a
hash, both readers order by `started_at`
(`sink_effect_lifecycle.py`, `sink_effect_diagnostics.py`), and attempts
change hands between workers whenever a lease is taken over. Skew can therefore
misorder attempts *across generations* when you reconstruct a sink-effect
timeline. Order by `generation` first and then by `started_at`, as in
[Sink Effect Recovery](sink-effect-recovery.md#diagnose).

So keep pack members' clocks roughly aligned — ordinary NTP is ample — so
attempt timelines reconstruct correctly. Nothing in the engine probes or
requires it, and no eviction, lease or barrier decision depends on it.

### Quick reference: leader vs follower death

| Situation | Signal | Operator action |
|---|---|---|
| **Leader dies** (clean) | seat expired, `runs.status='running'`, followers idle/exit | Check `elspeth resume <RUN_ID>`. Add `--execute` if eligible. |
| **Web server that led the run dies** | the same | none — a web server continues the run; to take it over, `elspeth abandon <RUN_ID> --execute`, **then** `elspeth resume <RUN_ID> --execute` |
| **Leader frozen** (holds the write lock) | Repeated SQLite write-lock warning | Confirm the frozen local holder before `kill -9 <pid>`. Let a waiting resume proceed or retry `elspeth resume <RUN_ID> --execute` if stopped. |
| **Follower dies** | `run_workers` follower row heartbeat-expired | none — leader auto-evicts + reaps; optionally re-`join` |
| **Two racing resumes** | one `leader_acquire`; loser `NonResumableRunError` | none — one CAS winner, loser is side-effect-free |

When you resume a Web run on the command line, the run keeps the user and
sign-in provider recorded in Landscape, even if that account is no longer active.
It reads only content that the run already accepted or that this user supplied to a
run in this store, and refusals already recorded stay in force. Files that
exist only in a Web session need the Web interface.
Pass the Landscape run ID, `--execute` and settings that name the original
Landscape and payload folder. For an enrolled deployment put `--managed`
before `resume`.

---

## See Also

- [Resume Failed Run](resume-failed-run.md) — the supported recovery
  primitive; this runbook describes the diagnostics that precede it.
- [Investigate Routing](investigate-routing.md) — for explaining a
  specific token's terminal path after recovery completes.
- [Landscape architecture](../architecture/landscape.md) — `token_work_items`
  reference and the scheduler trust-model invariants.
- [ADR-026: Durable Token Scheduler](../architecture/adr/026-durable-token-scheduler.md) — design context and the rationale for CAS-gated leases.
- [ADR-030: Multi-Worker Deployment Shape](../architecture/adr/030-multi-worker-deployment-shape.md) — the one-host WAL pack: leader/follower topology, epoch fencing, the wedged-lock-holder remediation, and the operator requirements summarized above.
