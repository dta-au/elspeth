# Replay and Verify Run Modes

Records one live run and then reruns it in two other ways. **Replay** answers
the recorded external calls from the audit trail and makes no network
requests. **Verify** makes the calls again and compares every response with
the recording.

```
source ─(urls)─> fetch_page (web_scrape) ─┬─(output)─> pages.jsonl
                                          └─(on_error)─> fetch_failures.jsonl
```

The pipeline fetches three pages from a small fixture server on
`127.0.0.1:8204` (`serve_pages.py`). Each fetch is an audited HTTP call. No
credentials, API keys or internet access are needed.

## Run it

```bash
./examples/replay_verify/run.sh
```

The launcher runs every step below and checks each one. It exits 0 only when
all of them behave as described. Expected result: `COMPLETED`, exit 0. The
refusals and the failed verify are expected, and the script checks each one
for its reason, not only for a non-zero exit code.

## The three modes

| `run_mode` | External calls | Configured sinks | What it proves |
|------------|----------------|------------------|----------------|
| `live` (default) | Made and recorded | Written | The normal run |
| `replay` | Served from the recording, **no network** | Not written; rows compared with the recording | The pipeline reproduces the recorded outputs from the recorded inputs |
| `verify` | Made again, then compared with the recording | Not written; rows compared with the recording | The world still returns what it returned when the run was recorded |

Replay and verify each write a new run to the same Landscape database. Its
`run_mode` column is `replay` or `verify`, and its `replay_from_run_id` column
names the recorded run. Neither mode publishes to a sink. At each sink
boundary, the canonical rows are compared with the recording (node, role,
ingest sequence, disposition and payload hash). Serialized file bytes are not
compared.

## Walkthrough (what `run.sh` does)

Commands run from the repository root. The transcript lines below come from a
real run. Run IDs and call IDs differ on every run.

### Step 1: live

```bash
python examples/replay_verify/serve_pages.py --port 8204 \
    --access-log examples/replay_verify/runs/access.log &
elspeth run --settings examples/replay_verify/settings.yaml --execute --format json
```

```
--- Step 1: LIVE run (fixture server up on port 8204) ---
  exit code: 0   run_id: a9a15111d5cb4c2bbe9c3936e7e5a7fb
  requests served: 3   rows written: 3   sha256: fe9361be6e075ac85b7b19cb4f14b4167cc404502b4aec3a3e60c6794b4d2a9e
  call_type  status   call_id
  http       success  ea8938e6e3a4
  http       success  f7e73252bd5f
  http       success  c403c008fdf8
```

Note the `run_id` from the final `execution_result` event.

### Step 2: replay, with the server stopped

Stop the fixture server. Then write a replay settings file: the same pipeline
with two extra top-level keys. `run.sh` generates it as
`runs/settings_replay.yaml`:

```yaml
run_mode: replay
replay_from: "a9a15111d5cb4c2bbe9c3936e7e5a7fb"   # the live run_id, quoted
# ... every other line exactly as in settings.yaml ...
```

`run_mode` and `replay_from` must be literal YAML. The CLI refuses
`ELSPETH_REPLAY_FROM` and the other admission fields when they come from the
environment. Quote the run ID so that YAML cannot read an all-digit ID as a
number.

```bash
elspeth run --settings examples/replay_verify/runs/settings_replay.yaml --execute --format json
```

```
--- Step 2: REPLAY run (fixture server STOPPED) ---
  port 8204 refuses connections
  exit code: 0   run_id: 0e899a8f114241439fb037bbf5db8fe9
  Each replayed call names the recorded call it was served from:
  call_type  replay_call   source_call
  http       534b57fc3f88  ea8938e6e3a4
  http       083642c7b960  f7e73252bd5f
  http       643bad538839  c403c008fdf8
  The sink boundary was compared, not published (virtual effect, same payload hash):
  run_mode  published  evidence  payload_hash
  live      1          returned  8540f7ca147b2141
  replay    0          virtual   8540f7ca147b2141
```

Nothing is listening on port 8204 during this step, and the server's access
log does not grow. Had replay tried the network, the connection would have
been refused and the run could not have reproduced the recording. Each
replayed call is recorded with `calls.source_call_id` pointing at the recorded
call it was served from. The sink effect is `virtual`: it was compared, not
published. Its payload hash equals the live run's. `output/pages.jsonl` is
still the live run's file, byte for byte.

### Step 3: verify, with the server running again

```yaml
run_mode: verify
replay_from: "a9a15111d5cb4c2bbe9c3936e7e5a7fb"
```

```bash
elspeth run --settings examples/replay_verify/runs/settings_verify.yaml --execute --format json
```

```
--- Step 3: VERIFY run (fixture server restarted, same pages) ---
  exit code: 0   run_id: 9cdf70f4eeff45ff83a561e6c64a6a9d
  Verdicts (call_verifications):
  verify_call   source_call   is_match  differences_json
  5263dcdd164a  ea8938e6e3a4  1         {}
  3f6bbeb8fb74  f7e73252bd5f  1         {}
  94a09ab026b1  c403c008fdf8  1         {}
```

Verify makes the three requests again. Each call gets one verdict row in the
`call_verifications` table.

### Where the verdicts land

`elspeth explain --run <verify-run> --token <token-id> --json --database
examples/replay_verify/runs/audit.db` includes that token's
`verification_decisions`; `--no-tui` prints MATCH, MISMATCH or UNAVAILABLE.
The interactive TUI shows all run verdicts when its Run summary is selected.
The read-only Landscape MCP `list_verification_decisions` tool returns all
verdicts for a run, including operation-scoped calls. Audit exports include
`call_verification` records under serialization version `audit-export-v4`.
Replay uses the recorded provider latency and rate limiter wait without
acquiring capacity. Verify measures both again on live calls.
`run.sh` asserts the explain and export results as well as the stored rows.
For direct inspection, use SQL or the read-only `query` tool:

```sql
-- The replay/verify runs and the run they came from
SELECT run_id, run_mode, replay_from_run_id, status FROM runs ORDER BY started_at;

-- Verify verdicts: one row per external call
SELECT current_call_id, source_call_id, is_match, differences_json
FROM call_verifications WHERE current_run_id = '<verify run_id>';

-- Replay lineage: which recorded call answered each replayed call
SELECT c.call_id, c.source_call_id
FROM calls c JOIN node_states n ON n.state_id = c.state_id
WHERE n.run_id = '<replay run_id>';
```

`is_match` is `1` when the live response is identical to the recording. It is
`0` when the two differ, and `differences_json` then carries the source and
current hashes.

## What is refused

`run.sh` exercises three negative cases:

| Case | Result | Real message |
|------|--------|--------------|
| `replay_from` names a run that does not exist | exit 1, before any run is recorded | `Configuration error: Replay/verify source run 'no-such-run' does not exist` |
| Any execution setting differs from the recorded run (here `http.timeout: 10` changed to `20`) | exit 4, before any plugin starts | `AuditIntegrityError: Replay execution settings differ from the source run at settings.transforms` |
| Verify after a page changed (`two-year` changed to `three-year` in a copy of `warranty.html`) | **exit 2** (a verification verdict, not an integrity failure), run recorded as `failed`, a `call_verifications` row with `is_match = 0` | `VerificationMismatchError: Verify sink output differs from the source run` |

The code also refuses the following. `run.sh` does not exercise these:

- A replay or verify run with `concurrency.max_workers` other than 1 (`Replay/verify requires concurrency.max_workers=1`). The *recorded* live run may use any worker count: the worker count is ignored when the settings are compared.
- `depends_on`, `collection_probes`, `commencement_gates`, Landscape export,
  telemetry exporters and Key Vault secrets.
- A source run that did not complete, or a changed graph, plugin version or
  plugin source file.
- Plugins outside the reviewed built-in inventory. At 0.8.1, every plugin
  that `elspeth plugins list` reports is in that inventory. A third-party
  plugin is refused even if it reuses a built-in name.
- Payloads or call evidence from the recorded run that are missing or have
  been tampered with.
- `elspeth resume` of a replay or verify run.

`elspeth validate` checks only the shape of the settings. It accepts a
`replay_from` that names a missing run. Source-run admission happens at
`elspeth run`.

## Why the fixture server is byte-deterministic

Verify compares each response with the recording, but ignores fields that change on every response by design:

- for any HTTP call, the `Date` header;
- for OpenAI-shaped chat-completion calls, the response `id` and `created`, `Content-Length` and the raw body size and encoding.

Everything else must match exactly. That list is a fixed set of named fields, so a server that varies any *other* field on every response, such as a request-id header, `Set-Cookie`, a CDN trace header or a rate-limit counter, is still recorded as a mismatch. `serve_pages.py` sends only `Content-Type` and `Content-Length`, so an unchanged page verifies cleanly and a changed page is the only way to get `is_match = 0`.

## Known limitations (0.8.1)

These describe how the code behaves today.

1. **Verify's list of ignored fields is fixed** (see [Run Modes](../../docs/reference/configuration.md#run-modes)). Other varying response fields still report mismatches, even when the content is the same. Call-comparison mismatch diagnostics state the exact policy.
2. An all-digit run ID must be quoted in YAML (`replay_from: "12345"`); unquoted it is read as a number and refused with `Replay/verify requires a literal replay_from run ID`.
Both `validate` and `run` now refuse a missing source run, including an absent
Landscape database, before resolving secrets or constructing plugins.
Replay and verify retain `sink_write` operations as durable records of the
virtual sink comparison. Their effect evidence says `virtual` with
`publication_performed=false`; these records do not claim that a file was
written. `run.sh` checks that evidence and that the live output hash is unchanged.

Earlier drafts of this example listed four more limitations. They were fixed in `release/0.8.1`, and this example asserts the fixed behaviour: OpenRouter/gateway LLM replay now matches its recording; verify ignores `Date`, `id` and `created`; a live run made with the default worker count can be replayed; and a verify mismatch exits 2 with `VerificationMismatchError` instead of a FATAL exit 4.

## Files

| Path | Purpose |
|------|---------|
| `settings.yaml` | The live pipeline (`run_mode: live`) |
| `serve_pages.py` | Deterministic local page server, with an access log for counting requests |
| `pages/*.html` | The three pages it serves |
| `input.csv` | Three URLs on `127.0.0.1:8204` |
| `run.sh` | The self-checking walkthrough |
| `output/pages.jsonl` | Written by the live run only |
| `runs/` | Landscape DB, payload store, generated replay/verify settings, per-step logs and the access log (all gitignored) |
