#!/usr/bin/env bash
# =============================================================================
# multi_worker — elspeth join: independent processes share one RUNNING run
#
# Backgrounds a LEADER (elspeth run), polls the audit DB read-only until the run
# is RUNNING with >=1 claimed work item, then launches WORKERS (default 1)
# FOLLOWERS via `elspeth join <run_id>`. After all processes exit it queries
# token_work_items grouped by lease_owner and asserts >=2 distinct workers each
# completed >=1 row.  ADR-030 "One-Host WAL Pack".
#
# Usage:   ./examples/multi_worker/run.sh        # leader + 1 follower (2-way)
#          WORKERS=3 ./examples/multi_worker/run.sh   # leader + 3 followers
# =============================================================================
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
cd "$PROJECT_ROOT"
source "$PROJECT_ROOT/examples/chaosllm_env.sh"

# The readiness poll and attribution queries read the audit DB through the
# sqlite3 CLI. The poll tolerates query errors (the DB may not exist yet), so a
# missing binary would surface only as a misleading "never reached RUNNING"
# timeout. Refuse up front instead.
if ! command -v sqlite3 >/dev/null 2>&1; then
    echo "ERROR: this launcher requires the sqlite3 command-line tool (e.g. apt install sqlite3)." >&2
    exit 2
fi

CHAOS_CONFIG="${ELSPETH_MULTI_WORKER_CHAOS_CONFIG:-examples/multi_worker/chaos_config.yaml}"
PIPELINE_CONFIG="examples/multi_worker/settings.yaml"
DB="examples/multi_worker/runs/audit.db"
CHAOS_PORT=8199
CHAOS_PID=""
LEADER_PID=""
FOLLOWER_PIDS=()
WORKERS="${WORKERS:-1}"
BARRIER_DIR=""

if [[ ! "$WORKERS" =~ ^[1-9][0-9]*$ ]]; then
    echo "ERROR: WORKERS must be a positive integer." >&2
    exit 2
fi

export PYTHONPATH="$PROJECT_ROOT/src:$PROJECT_ROOT/elspeth-lints/src:$PROJECT_ROOT${PYTHONPATH:+:$PYTHONPATH}"
if ! .venv/bin/python examples/multi_worker/start_barrier.py --check-fanout examples/multi_worker/input.jsonl "$WORKERS"; then
    exit 2
fi

stop_children() {
    local pid attempt alive
    for pid in "$@"; do
        kill -0 "$pid" 2>/dev/null && kill -TERM "$pid" 2>/dev/null || true
    done
    # Three seconds is enough for normal CLI teardown and well inside the
    # barrier's 60-second startup budget. Never wait indefinitely on a stop.
    for attempt in $(seq 1 30); do
        alive=0
        for pid in "$@"; do
            if kill -0 "$pid" 2>/dev/null; then alive=1; fi
        done
        if [ "$alive" -eq 0 ]; then break; fi
        sleep 0.1
    done
    for pid in "$@"; do
        kill -0 "$pid" 2>/dev/null && kill -KILL "$pid" 2>/dev/null || true
    done
}

cleanup() {
    local status=$?
    trap - EXIT INT TERM
    # Stop all workers together, then the server, even on a failed launch.
    local -a children=()
    if [ -n "$LEADER_PID" ]; then children+=("$LEADER_PID"); fi
    if [ ${#FOLLOWER_PIDS[@]} -gt 0 ]; then children+=("${FOLLOWER_PIDS[@]}"); fi
    if [ ${#children[@]} -gt 0 ]; then stop_children "${children[@]}"; fi
    if [ -n "$CHAOS_PID" ] && kill -0 "$CHAOS_PID" 2>/dev/null; then
        echo ""
        echo "Stopping ChaosLLM server (PID $CHAOS_PID)..."
        stop_children "$CHAOS_PID"
    fi
    [ -n "$BARRIER_DIR" ] && rm -rf "$BARRIER_DIR"
    exit "$status"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
# SIGKILL cannot run the EXIT trap; an interrupted host may leave this directory.

# Clean previous run artifacts
rm -f examples/multi_worker/runs/audit.db examples/multi_worker/runs/audit.db-wal examples/multi_worker/runs/audit.db-shm
rm -rf examples/multi_worker/runs/payloads  # belongs to the database
rm -f examples/multi_worker/output/results.json examples/multi_worker/output/quarantined.json
mkdir -p examples/multi_worker/runs examples/multi_worker/output
BARRIER_DIR="$(mktemp -d "$PROJECT_ROOT/examples/multi_worker/runs/start-barrier.XXXXXX")"
export ELSPETH_DEMO_BARRIER_DIR="$BARRIER_DIR"
export ELSPETH_DEMO_BARRIER_WORKERS="$((WORKERS + 1))"
export ELSPETH_DEMO_BARRIER_DB="$PROJECT_ROOT/$DB"

echo "=== multi_worker (elspeth join) — leader + $WORKERS follower(s) ==="
echo ""

# --- Start ChaosLLM (errorworks bug: must use --workers 1) ---
if { true >"/dev/tcp/127.0.0.1/$CHAOS_PORT"; } 2>/dev/null; then
    echo "ERROR: port $CHAOS_PORT is already in use; refusing to attach to an unowned service." >&2
    exit 1
fi
echo "Starting ChaosLLM server on port $CHAOS_PORT..."
.venv/bin/chaosllm serve --config "$CHAOS_CONFIG" --port "$CHAOS_PORT" --workers 1 &
CHAOS_PID=$!
echo "Waiting for ChaosLLM to be ready..."
for i in $(seq 1 30); do
    if ! kill -0 "$CHAOS_PID" 2>/dev/null; then echo "ERROR: ChaosLLM failed to start."; exit 1; fi
    if curl -sf "http://127.0.0.1:$CHAOS_PORT/health" > /dev/null 2>&1; then
        echo "ChaosLLM is ready."; echo ""; break
    fi
    sleep 0.5
done
if ! kill -0 "$CHAOS_PID" 2>/dev/null || ! curl -sf "http://127.0.0.1:$CHAOS_PORT/health" > /dev/null 2>&1; then
    echo "ERROR: ChaosLLM not responding after 15 seconds."; exit 1
fi

# --- Launch LEADER (background) ---
echo "Launching leader: elspeth run --execute ..."
ELSPETH_DEMO_BARRIER_ROLE=leader .venv/bin/python examples/multi_worker/start_barrier.py run --settings "$PIPELINE_CONFIG" --execute &
LEADER_PID=$!

# --- Poll audit DB (read-only) for RUNNING run with >=1 claimed work item ---
# Readiness criterion (design D4): RUNNING is not enough; require >=1 'leased'
# token_work_item so the leader has demonstrably begun processing before a
# follower attaches. Bounded retry; no artificial sleep widens the join window.
RUN_ID=""
for attempt in $(seq 1 60); do
    RUN_ID="$(sqlite3 "file:${DB}?mode=ro" \
        "PRAGMA query_only=ON; SELECT run_id FROM runs WHERE status='running' LIMIT 1;" 2>/dev/null || true)"
    if [ -n "$RUN_ID" ]; then
        CLAIMED="$(sqlite3 "file:${DB}?mode=ro" \
            "PRAGMA query_only=ON; SELECT COUNT(*) FROM token_work_items WHERE run_id='$RUN_ID' AND status='leased';" 2>/dev/null || echo 0)"
        if [ "${CLAIMED:-0}" -ge 1 ]; then
            echo "Leader RUNNING (run_id=$RUN_ID) with $CLAIMED claimed item(s); joining."
            break
        fi
    fi
    # Guard: leader may have already finished (degenerate fast-drain race, design risk #1)
    if ! kill -0 "$LEADER_PID" 2>/dev/null; then
        echo "WARNING: leader exited before a follower could join (fast-drain race)." >&2
        break
    fi
    sleep 0.5
done
if [ -z "$RUN_ID" ]; then
    echo "FAIL: leader never reached RUNNING within the poll window." >&2
    exit 1
fi

# --- Launch FOLLOWERS (same --settings => identical config_hash; NO --execute) ---
for i in $(seq 1 "$WORKERS"); do
    echo "Launching follower $i: elspeth join $RUN_ID ..."
    ELSPETH_DEMO_BARRIER_ROLE=follower ELSPETH_DEMO_BARRIER_SLOT="$i" .venv/bin/python examples/multi_worker/start_barrier.py join "$RUN_ID" --settings "$PIPELINE_CONFIG" &
    FOLLOWER_PIDS+=("$!")
done
ELSPETH_DEMO_BARRIER_DIR="$BARRIER_DIR" .venv/bin/python - "$LEADER_PID" "${FOLLOWER_PIDS[@]}" <<'PY'
import json
import os
import pathlib
import sys

directory = pathlib.Path(os.environ["ELSPETH_DEMO_BARRIER_DIR"])
staging = directory / "workers.json.tmp"
staging.write_text(json.dumps([int(pid) for pid in sys.argv[1:]]))
os.replace(staging, directory / "workers.json")
PY

# --- Reap leader + followers; fold every non-zero exit into the final verdict ---
# A clean run has the leader AND every follower exit 0 (README "Exit-code
# semantics": 0 = clean departure; 1-4 are all failures). `wait` is guarded by
# `if` so a non-zero exit does not trip `set -e` before we can record it.
WORKER_FAILED=0
if wait "$LEADER_PID"; then
    LEADER_EXIT=0
else
    LEADER_EXIT=$?
    echo "WARNING: leader exited non-zero ($LEADER_EXIT)." >&2
    WORKER_FAILED=1
fi
echo "Leader exited ($LEADER_EXIT)."
if [ "$LEADER_EXIT" -ne 0 ]; then
    # Bounded: TERM, then KILL, so a follower that cannot stop never hangs the wait below.
    stop_children "${FOLLOWER_PIDS[@]}"
fi
for pid in "${FOLLOWER_PIDS[@]}"; do
    if wait "$pid"; then
        echo "Follower $pid exited cleanly (0)."
    else
        follower_exit=$?
        echo "Follower $pid exited non-zero ($follower_exit) (see exit-code semantics in README)." >&2
        WORKER_FAILED=1
    fi
done

# --- Attribution query (read-only): per-worker completed rows ---
# NOTE: token_work_items.lease_owner is cleared to NULL when an item transitions
# to terminal/failed (the mark_terminal / mark_failed write sets lease_owner=NULL).
# Attribution comes from scheduler_events:
#
#   mark_pending_sink (LEASED→PENDING_SINK): emitted by the worker that ran the
#     transform and handed off to sink.  from_lease_owner = that worker.  This is
#     the correct per-worker attribution source in multi-worker mode because the
#     leader later drains follower PENDING_SINK rows and terminates them under the
#     leader's lease_owner — so mark_pending_sink_terminal always shows the leader
#     even for rows the follower actually processed.
#
#   mark_failed (LEASED→FAILED): emitted by the worker that had the lease when
#     the item failed. from_lease_owner = that worker.
echo ""
echo "Per-worker attribution (scheduler_events grouped by from_lease_owner):"
sqlite3 "file:${DB}?mode=ro" <<SQL
PRAGMA query_only = ON;
SELECT
  se.from_lease_owner,
  w.role,
  COUNT(*) AS completed_rows
FROM scheduler_events se
LEFT JOIN run_workers w ON w.worker_id = se.from_lease_owner AND w.run_id = se.run_id
WHERE se.run_id = '$RUN_ID'
  AND se.event_type IN ('mark_pending_sink', 'mark_failed')
  AND se.from_lease_owner IS NOT NULL
GROUP BY se.from_lease_owner, w.role
ORDER BY w.role DESC, completed_rows DESC;
SQL

# --- Assertion: >=2 distinct workers each completed >=1 row ---
WORKER_COUNT="$(sqlite3 "file:${DB}?mode=ro" \
  "PRAGMA query_only=ON; SELECT COUNT(*) FROM (SELECT from_lease_owner FROM scheduler_events WHERE run_id='$RUN_ID' AND event_type IN ('mark_pending_sink','mark_failed') AND from_lease_owner IS NOT NULL GROUP BY from_lease_owner HAVING COUNT(*) >= 1);" 2>/dev/null || echo 0)"
TOTAL_ROWS="$(sqlite3 "file:${DB}?mode=ro" \
  "PRAGMA query_only=ON; SELECT COUNT(*) FROM token_outcomes WHERE run_id='$RUN_ID' AND completed=1 AND outcome IN ('success','failure');" 2>/dev/null || echo 0)"

echo ""
# PASS requires BOTH signals: the attribution assertion (>=2 workers each
# completed a row) AND every worker process exiting cleanly. Either alone is
# insufficient -- a non-zero worker exit means the demonstration did not run
# cleanly even if >=2 workers happened to record rows first.
if [ "$WORKER_FAILED" -ne 0 ]; then
    echo "✗ FAIL: a worker process exited non-zero (see warnings above); the run did not complete cleanly." >&2
    exit 1
elif [ "${WORKER_COUNT:-0}" -ge 2 ]; then
    echo "✓ PASS: leader + $((WORKER_COUNT-1)) follower(s) shared $TOTAL_ROWS rows across $WORKER_COUNT workers"
    exit 0
else
    echo "✗ FAIL: only ${WORKER_COUNT:-0} worker(s) completed rows; expected >=2 (join-window race? raise WORKERS or row count)" >&2
    exit 1
fi
