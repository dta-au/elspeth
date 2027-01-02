# Runbook: Sink Effect Recovery

Use this runbook when a run has durable sink debt, an effect lease expired, or
an external call may have completed without its response reaching ELSPETH. It
applies to Landscape schema epoch 61 and the `sink-effect-v1` protocol.
Keep the payload store with its Landscape database for recovery.
Recovery refuses to retry delivery if the decision and the original
scheduler event disagree. A limiter refusal with
`request_sent=false` means that particular request never left the client.
It tells you nothing about an earlier attempt.
Use the coordinator's reconciliation decision for the effect.

This release accepts only `audit-export-v5`. The
[schema compatibility runbook](staging-session-db-recreation.md) authorizes no
automatic migration, reset, restamping or downgrade.

Sink-effect recovery is fail closed. Do not edit Landscape rows, delete target
objects, or repeat a sink request by hand. Those actions destroy the evidence
the coordinator needs to decide whether publication occurred.

## Mental model

Every publication follows this durable state sequence:

```text
RESERVED -> PREPARED -> IN_FLIGHT -> FINALIZED
```

- `RESERVED` fixes the logical effect, its ordered members, target identity,
  role, and predecessor stream position. Inspection runs under a preparation
  claim and each attempt is recorded before the call.
- `PREPARED` stores the exact immutable plan before external publication.
- `IN_FLIGHT` gives one worker a bounded lease and records commit and
  reconcile attempts before each call.
- `FINALIZED` binds the exact result descriptor and member outcomes. The
  resulting artifact records `publication_performed` and the evidence kind.

Effects targeting a replacing or append stream have a predecessor chain. A
new effect is a **blocked successor** until its predecessor is `FINALIZED`;
this prevents a later generation from overtaking uncertain earlier work.
An output has one such chain in a run, also when it receives rows directly and
as another output's fallback. A resumed run checks open writes before new
ones. A held fallback delays only rows that need that output. The primary
continues its other groups.

Inspection and reconciliation answer different questions. `inspect_effect`
runs before a plan exists and describes the current target so preparation can
bind the correct predecessor. An adapter may explicitly return
`NO_INSPECTION_REQUIRED` when target inspection is unnecessary. After a plan
exists, `reconcile_effect` asks whether that exact plan was applied and returns
one of three closed results:

- `NOT_APPLIED` reports absence. The coordinator may commit once if the
  history also proves this is safe.
- `APPLIED_WITH_EXACT_DESCRIPTOR`: exact application is proven. The
  coordinator finalizes from the returned descriptor without another commit.
- `UNKNOWN` means the target cannot prove whether the write happened.
  The coordinator leaves that write open and continues independent work.

There is no safe speculative commit after `UNKNOWN`.

Dataverse and Power Automate check each row. The other outputs check the
whole write together. Later writes in the same output chain wait for the
open write. Independent outputs go ahead. The run ends as failed and
resumable with one report of the uncertain writes. Web recovery leaves a
failed run alone. A resume checks the open writes again and can finish them
when the target proves exact application. If a planned pipeline write never
began, a fresh check that proves `NOT_APPLIED` also lets it finish.

A target that could not be asked gives no verdict. Restore
access and resume. This covers a refused connection, a timeout, refused access,
a busy service, a locked database and a missing folder. The attempt is recorded
as `response_lost`, no commit follows that refusal, and the command ends with exit code 1
and, for the local file, database, Dataverse and audit bundle outputs, with a
message that names the output plugin.

One case is not a refusal. A local file output that replaces its file
(`mode: write` without `collision_policy: fail_if_exists`) does so whatever the
earlier file holds. When the earlier file was changed, removed or put back
before the run's first write to it was swapped in, the coordinator records the
reconciliation, returns the effect to `RESERVED`, inspects the file again,
stores a new plan and replaces the file. All attempts stay on record: the
earlier inspection, the reconciliation with the file it was planned for and the
file it found, and the new inspection. A file that this run already swapped in
is not written again.

## Diagnose

1. Stop any automated retry loop around the affected run. Do not stop healthy
   workers solely because one effect has a live lease.
2. Record the `run_id`, `effect_id`, sink name, deployment revision, current
   worker identities, and the external target's own immutable version or
   transaction identity when available.
3. Load the history for this `effect_id` through MCP `get_sink_effect_history`. It reports safe effect, member, and attempt
   records without exposing raw target, plan, or evidence JSON. The web
   interface must show this history too. Its current diagnostic shows the
   attempts and member counts. Use MCP for individual member records.
4. Check the durable state, lease owner/generation/expiry, predecessor ID, and
   ordered attempts. A commit attempt left at `intent` after process loss is
   converted to `response_lost` only under **leader-token authority**.
   `mark_response_lost` is leader-fenced
   like every other sink-effect verb (ADR-048). Read the attempts in the order
   of `attempt_ordinal` (`attempt_index` in the history and in the export).
   `started_at` only says what the worker's clock showed. Attempts change hands
   between workers on takeover, so that time can run backwards between two of them.
5. Check the target using its native immutable metadata or **target-side
   ledger**. Do not infer absence from a network timeout, an empty cache, or a
   different credential view.

## Recovery decision

| Observed condition | Safe action |
|---|---|
| `RESERVED` | Resume normally. A pipeline output inspects the target again each time it claims preparation. |
| `PREPARED`, no live lease | Resume normally. The coordinator acquires the lease and reconciles before any commit. |
| `IN_FLIGHT`, lease live | Leave it alone. A second worker must not steal a live generation. |
| `IN_FLIGHT`, lease expired | Resume through the coordinator. Only the run's leader may take over the lease (ADR-030 D2). Takeover checks expiry on the Landscape database clock and increments the generation. |
| A commit returned and its result is durable | Resume normally. The coordinator reuses the returned result and finalizes without another commit. |
| Commit outcome is `response_lost` | Reconcile the exact stored plan. Continue only from the closed result below. |
| Reconcile says `NOT_APPLIED` | The coordinator may make the one planned commit when the history permits it. Absence alone cannot settle an earlier contradiction. |
| Reconcile says `APPLIED_WITH_EXACT_DESCRIPTOR` | Finalize from the exact descriptor; do not commit again. |
| Reconcile gave no verdict (`response_lost`) | Restore access to the target and resume. The coordinator asks again. |
| Reconcile says `UNKNOWN` | Keep the uncertain write and its successors blocked. Do not commit or manually finalize. [Check the target](#finish-the-work-after-unknown). |
| `FINALIZED` | Reuse the durable finalization. Scheduler repair may close remaining pending-sink work without re-publication. |

Lease takeover is a fencing operation, not permission to guess. The new owner
must use the persisted plan, close abandoned attempts under the new generation,
and reconcile before it can publish. A stale owner cannot finalize after its
lease or generation is lost.

### Resume right after a message that an output gave no verdict

If the write lease is still live, a resume started at once logs a warning
with the maximum wait in seconds and waits up to about five minutes for the
lease to expire. Let it wait.

### Finish the work after `UNKNOWN`

1. Check the uncertain rows at each named target. Preserve the target's
   evidence. Rows listed as waiting have a different status. They still
   need their turn at that output. Independent writes may already be complete.
2. If the target can prove the write, resume the same run with
   `elspeth resume <run_id> --settings <settings.yaml> --execute`. A resume
   checks again without repeating confirmed writes. For Dataverse, follow
   the [record check](#dataverse) below.
3. Without proof, resuming cannot finish this write. After a commit attempt,
   restoring the earlier file or recreating an empty ledger is no proof.
   Two cases can finish. If a CSV append refused an unfinished quoted cell,
   close the quoted cell in the file and resume the same run with unchanged
   settings. If a planned pipeline write never began, a fresh check that
   proves `NOT_APPLIED` lets the run use that plan.
4. For a separate repair run, include only the rows you verified are missing.
   Exclude rows already present and outputs that already received them.
   Keep the original run and its evidence. Use a separate destination or
   append safely so the repair preserves completed rows. Account separately
   for waiting rows in their original order. If you cannot tell whether a
   row arrived, leave it out until its owner can resolve it.
   After a separate repair run, do not resume the original run. It can
   still send these rows.

Row numbers count from one across sources in ingestion order. For more than
64 separate ranges, give the reference to the operator. It is the effect ID
for `get_sink_effect_history`. Match `uncertain_member_ordinals` to each
member's `ordinal` and add one to `ingest_sequence`. A lookup that received
no answer alone does not put a member on this list.

## Target-specific checks

### Local files

Local append and replacement recovery requires the supported filesystem
semantics documented by the adapter. Preserve the target and any code-owned
staging files until reconciliation completes. A divergent final file,
unsupported filesystem, ambiguous rename result, or unverifiable tail is
`UNKNOWN`; do not append or replace it again. An earlier file that the run was
about to replace is the exception described under "Mental model".

Before you resume a run whose output is on a network share, check that the
share is mounted: a run that was cut after its write and is resumed while the
folder exists but the share is not mounted finds neither the output nor its
staged file and records `UNKNOWN`. Remount the share and resume. If the
file was swapped in and proves the planned write, the run finishes that
write without replacing the file again. Otherwise follow the
[recovery steps](#finish-the-work-after-unknown).

Leave **staging cleanup** to the adapter. In the target directory it removes
up to 16 matching temporary `.building` files at least an hour old per sweep.
Cleanup must respect configured age, byte and count budgets. The current
sweep uses the fixed limits above.

### Object stores

Use conditional create/replace and immutable version, ETag, or metadata
witnesses. A timeout after the request body was sent is response-lost, not
`NOT_APPLIED`. Reconcile the exact key and planned content hash. Never turn a
precondition failure into an unconditional overwrite.

Remote effect bodies stage in a filesystem spool: `ELSPETH_EFFECT_SPOOL_DIR`
when set, otherwise the project-local `.elspeth/sink-effect-spool/`. The spool
must live on storage that shares the landscape DB's durability. A staged body
lost to a reboot or cleaner is not fatal: before commit the coordinator
re-derives it from durable member payloads and verifies it against the
plan-sealed staged hash, failing closed if the re-derivation diverges. Do not
change the spool location while effects are PREPARED but not FINALIZED — plans
seal their effect-addressed stage path, so a moved spool fails closed with
"stage is not the configured effect-addressed path" until the original
location is restored.

### Database sinks

Provision the adapter's target-side ledger and its uniqueness constraints with
the database schema-owner role before deployment. The runtime role remains
DML-only and must not create or alter the ledger. The data mutation and ledger
claim must share the target transaction. Missing ledger DDL, insufficient
permissions, or a transaction boundary that cannot prove the effect ID is a
preflight failure.

A ledger that is missing next to an existing target table is `UNKNOWN`: the
record of the write is gone. If the target table is missing too, the
connection leads to another or an empty database, and that gives no verdict.

A row with a field the target table has no column for is refused whole: none of
its values are written. It is recorded with a reason that names the fields and
follows the output's `on_write_failure`; the other rows are written. A field
declared in the output's schema that the table does not have is a configuration
error: it stops the write, and no row is refused for it.

### Dataverse

This adapter reconciles durable member sub-effects. Recovery is per member;
one uncertain member must not cause already proven members to be submitted
again.

`elspeth resume` can finish a run that writes to Dataverse. It skips rows
with a confirmed result and looks up the others. An exact match confirms the
row. Before any `UNKNOWN` answer, a missing record lets the run send the row
even if Dataverse previously refused it. For a differing record, the decision
depends on the earlier writes in the table below.

| What the audit trail holds for this row's writes | A differing record |
|---|---|
| Nothing was sent: no access token, no address for the host, or no connection to Dataverse | `NOT_APPLIED`: the row is sent |
| Every request was answered with 400, 401, 403, 404, 409, 412, 413 or 429 | `NOT_APPLIED`: the row is sent again |
| Dataverse answered 429 or 503, and the run was stopped while the repeated request waited for its turn under the rate limit | No new lookup: the row is sent again. It is an update by key, so no second record appears |
| Any other case: a request was cut or had no answer on an open connection, got another error, such as 408, 425 or a server error, or the process ended during the write | `UNKNOWN`: the write may have arrived, and another user may have changed the record since |

Each write of the row counts, and within a write each request: one that may
have arrived is enough for `UNKNOWN`. Correct the cause, such as an expired
permission or a missing connection, before you resume.

When a member is first reconciled before any write attempt, a single existing
record that differs from the plan does not block it: the member performs its
declared upsert. An exact existing record lets the member finalize without a
write.

A lookup that Dataverse did not answer, or answered with 401, 403, 408, 429 or a
server error, gives no verdict; the next resume looks the row up again. The same
holds for an answer that says nothing about the record, such as a redirect, 400
or a page that is not JSON, if no write of the row can have been applied. The
message names the status. For 400, check the key and column names: if the
pipeline names them wrongly, correct it and start a new run, because a resume
refuses changed settings. Two records for one key, and after a write that may
have arrived a differing record or such an answer, are recorded as `UNKNOWN` and
kept.

After `UNKNOWN`, verify the changes with the record owner. If the run never
attempted the write and a fresh lookup finds no record, resuming the same
run sends the row. Two matches or one different record still block it.
After a write attempt, leave exactly one record with the planned key and
values. With the owner's agreement, enter the mapped values in Dataverse
by hand if necessary. Resume the same run. An exact match finishes the row
without another update.

A row whose alternate key is missing, empty or not text, that lacks a mapped
field, or whose lookup value is not a record reference is refused before any
request. The reason names the field and never the value.

When rows of one write share an alternate key, the first row is sent and each
later one is refused before any request. A refused row is recorded with its
reason and follows the output's `on_write_failure`, like any other refused row;
the run continues. Keys are the text values of the row's key field and are
compared exactly, without any case folding: two values that differ only in case
are two keys here, and if the table treats them as one record the later row
replaces the earlier one. The first row in the write's recorded order is always
the one sent, so a resumed run refuses the same rows. If Dataverse then
rejects the first row, the later ones stay refused. Rows that share an
alternate key in two separate writes are written in order, each write is
recorded, and the last row's values remain.

### Power Automate

The flow checks the same delivery ID again. An applied receipt completes
the member. The [flow contract](../reference/power-automate.md) also lets
the flow prove safe absence or a durable rejection. Only those two status
answers authorize a write with that ID. A durable rejection returns the
same refusal for routing.

### Audit exports

Audit exports derive a sealed snapshot into a private bounded spool, then
publish immutable content through the same coordinator. The spool closes after
candidate registration. Preserve the content store and candidate references
during diagnosis. The signer key ID
and signer version are public identities; signing keys are resolved from
the configured secret reference and are never stored in Landscape.

## Operator repair boundary

An operator may restore service, correct credentials or target availability,
provision approved target ledger DDL, and resume the coordinator. Do not
provision an empty ledger for a run that has already written. An operator
must not manufacture a descriptor, change the plan hash, mark an effect
`FINALIZED`, or convert `UNKNOWN` to `NOT_APPLIED` with SQL. If native target
evidence cannot establish an exact result, preserve the incident as
`UNKNOWN`, keep successors blocked, and choose an explicit business repair
outside the original effect stream.

## Completion checks

- The effect is `FINALIZED`, or remains explicitly `UNKNOWN` and blocked.
- Every finalized artifact's `publication_performed` agrees with its evidence:
  `returned`/`reconciled` are true; `inherited`/`virtual` are false.
- Member outcomes are disjoint and complete for the effect partition.
- A predecessor stream advances only through finalized effects.
- Pending scheduler work closes from durable finalization evidence without
  another external publication.
- Staging and candidate cleanup stayed bounded and reference-safe.

See also [Scheduler Lease Recovery](scheduler-lease-recovery.md) for token-work
leases and [Configuration Reference](../reference/configuration.md) for audit
export resource and signing limits.
