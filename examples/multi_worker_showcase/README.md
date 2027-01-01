# multi_worker_showcase

A self-verifying 4-worker swarm demonstrating `elspeth join` at scale. Ten
JSONL batches fan out into 200 durable child work items, and four cooperating
OS processes (1 epoch-fenced leader + 3 claim-only followers) divide them over
a single RUNNING run. The launcher fails unless at least two workers actually
process outcomes.

---

## What This Shows

ELSPETH 0.6.0 ADR-030 ("One-Host WAL Pack") lets independent OS processes share
a single in-flight run over one WAL SQLite audit DB. One process is the epoch-
fenced **leader** (ingests rows, owns barriers, writes sinks, finalises the run);
the others are **followers** (claim READY token work items from the queue, run
the transform, mark dispositions — never write sinks). The run coordination state
lives in the DB. The demonstration barrier also uses local files. The launcher reads the live `run_id` from `runs` and passes it to
followers. Admission requires an identical `config_hash` and a compatible graph and implementation.

### Pipeline DAG

```
input/input.jsonl (10 batches × 20 texts)
  └─> json_explode ─> demonstration_start_barrier ─> 200 child items ─> (llm: sentiment)
                                                ├─> output/results.json
                                                └─> output/quarantined.json
```

The fan-out is operationally important. Source rows are atomically claimed by
the leader as they are ingested, so many direct source rows do not form a
follower-visible READY backlog. `json_explode` creates new durable child work
items; those committed children are what the followers can claim.

---

## Running

Use Linux with `/proc`, `sqlite3`, `curl` and port 8199 free. [Install the repository environment](../README.md#quick-start) with the `dev` extra first.
Choose one command per disposable checkout. Each launch clears the audit database,
payloads and results for `multi_worker_showcase`.

```bash
./examples/multi_worker_showcase/run.sh           # leader + 3 followers (4-way)
WORKERS=1 ./examples/multi_worker_showcase/run.sh  # smaller swarm for quick dev

# Opt in to retry/error-routing faults; this may end PARTIAL and fail the
# launcher's clean-run assertion.
ELSPETH_MULTI_WORKER_SHOWCASE_CHAOS_CONFIG=examples/multi_worker_showcase/chaos_config_faults.yaml \
  ./examples/multi_worker_showcase/run.sh
```

The default `chaos_config.yaml` adds latency but injects no terminal faults, so
the self-verifying concurrency demonstration has a deterministic exit-0
contract. `chaos_config_faults.yaml` retains the resilience profile separately.

The script:
1. Generates a process-scoped audit fingerprint key when the operator has not
   already configured one, then starts ChaosLLM (`--workers 1`) on port 8199.
2. Backgrounds the **leader** through the example entrypoint, which registers the demonstration transform and invokes the ordinary CLI.
3. Polls the audit DB (read-only) for a `RUNNING` run with ≥1 leased
   work item, then launches `WORKERS` **followers** with
   `examples/multi_worker/start_barrier.py join "$RUN_ID" --settings "$PIPELINE_CONFIG"` (no `--execute` —
   `join` executes unconditionally).
4. Tails live `token_work_items` status counts every ~2s while the leader runs.
5. Reaps all PIDs, renders an ASCII stats card, and asserts that every process
   exited cleanly and at least two workers processed outcomes.

Expected output: exit 0, `✓ PASS`, a stats card showing four registered
workers, 200 completed outcomes (successful plus failed), rows/sec, and
per-worker attribution. An admitted-but-idle swarm now exits non-zero.

The fake inline token is required by the OpenAI-compatible client but is sent
only to `127.0.0.1`. No real OpenRouter credential or service is used.

---

## Start Barrier

The example's start barrier makes the worker-sharing demonstration deterministic; operators running real multi-worker pipelines do not need it. Each worker holds its first exploded row before the first LLM call until all requested workers have active membership and live leased work. The first batch has 20 children, so the launcher rejects more than 19 followers. A missing or exited worker fails explicitly within 60 seconds, shortened when needed to retain a 10-second margin before its actual item lease expires.

---

## Exit-Code Semantics for `elspeth join`

| Code | Meaning |
|------|---------|
| `0`  | Clean departure — the follower left after the run reached a terminal status or its record disappeared. This does not mean the run succeeded: the departure message names the status (`run ended with status failed`, for example) |
| `1`  | Setup error or admission refusal, including `JoinRefusedError` for a config-hash mismatch |
| `2`  | FollowerSeatDeadError — no live leader while the run is still running — follow the CLI recovery message |
| `3`  | SIGINT / RunWorkerEvictedError |
| `4`  | Framework / Tier-1 error |

*Note: exit 2 (FollowerSeatDeadError) is present in the live CLI but missing
from the 0.6.0 design spec's exit-code list — a spec erratum, intentionally
retained here.*

The `run.sh` cleanup trap kills any still-running followers and the ChaosLLM
server on exit. Any non-zero leader or follower exit fails the launcher.

---

## Output

- `output/results.json` — JSONL of successfully processed rows (sentiment analysis)
- `output/quarantined.json` — JSONL of rows with non-retryable errors or exhausted retries

Both files plus the audit DB are git-ignored (`examples/**/output/*` +
`examples/**/runs/*`).

---

## Key Concepts

- **ADR-030 One-Host WAL Pack** — epoch-fenced leader + N−1 claim-only followers
  sharing one WAL SQLite audit DB over a single run
- **`elspeth join`** — follower admission: verifies `config_hash` match,
  requires `status='running'` and live leader heartbeat
- **Durable fan-out** — `json_explode` turns leader-preclaimed source batches
  into follower-claimable READY child items
- **Self-verifying swarm** — the launcher requires clean child exits and at
  least two distinct processing owners

---

## CI / Dogfood Note

`multi_worker_showcase` is the heaviest multi-worker example (200 outcomes
across four processes).
Do not gate dogfood completion on this example. Use `examples/multi_worker/`
(leader + 1 follower, 120 rows) for bounded smoke testing.
