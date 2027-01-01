#!/usr/bin/env bash
# full-suite-gate.sh — the pre-merge gate, run the way CI runs it, with the
# exit code of every stage written down.
#
# Canonical form of the suite invocations this repo's agents typed by hand,
# measured from the session transcripts on 2026-09-09 (54,325 Bash calls):
#   python -m pytest 4146 · `pytest ... | tail` 2828 (masks the exit code — the
#   form AGENTS.md bans, and it outnumbered the correct `> log; echo exit=$?`
#   form 1001 nearly 3:1) · ruff check 926 · mypy 756 · setsid nohup 373 ·
#   .done marker 1137 · elspeth-lints --rules all 242 · -m testcontainer -n 0 116
#
# DRY-RUN BY DEFAULT: prints the preflight facts and the exact commands, runs
# nothing. --execute runs them in the foreground: from an agent shell, launch it
# as a background task so the harness reports its exit. --execute --detach runs
# them in their own session (setsid nohup) and returns at once; use it only for a
# run that must outlive the calling session, and wait with scripts/wait-for.
#
# Stages (--stages, comma-separated; default: ruff,pytest):
#   ruff          ruff check + ruff format --check over src/ tests/ scripts/ examples/
#                 elspeth-lints/src/   (CI "Static analysis", pre-push hygiene)
#   mypy          mypy src/ elspeth-lints/src/
#   contracts     scripts/check_contracts.py against the refs/remotes/origin/main merge base
#                 + generate_skill_inventory.py --check
#   lints         elspeth-lints check --rules all --root src/elspeth, keyless
#                 (shape-only verification). The corpus is EXPECTED to be non-zero
#                 while the judge-signature stage is open (AGENTS.md), so this stage
#                 records the finding count and is not fatal unless --lints-strict:
#                 compare the count before and after your change, not to zero.
#   pytest        pytest -p no:dotenv tests/ — the default selection = CI's "Test" job. The
#                 marker expression comes from pyproject addopts; this script never
#                 passes -m for it. It does NOT cover timing_sensitive tests.
#   timing        pytest -p no:dotenv tests/ -n 0 with CI's timing-job marker expression,
#                 copied exactly from .github/workflows/ci.yaml (a unit test pins
#                 the two together). Bare `-m timing_sensitive` also selects
#                 testcontainer ids, so it is NOT the CI selection.
#                 Run separately from other suites to reduce host contention.
#   testcontainer pytest -p no:dotenv tests/ -m testcontainer -n 0 — CI's required PostgreSQL job.
#                 Needs Docker; serial by design. Run it if you touched schema, SQL,
#                 session/Landscape persistence, or a lock. Score against the known
#                 flake list, not against zero.
#
# What the preflight enforces (each line is a past incident):
#   - refuses when ELSPETH_JUDGE_METADATA_HMAC_KEY is in the environment ([O1]):
#     18 ids fail on every tree and lint verification silently becomes full HMAC
#   - refuses when the tree has no .venv (subprocess tests fail as assertion errors)
#   - proves the tree under test: elspeth.__file__ and elspeth_lints.__file__ must
#     resolve inside this tree. Both `-o pythonpath=` (in-process; the ini setting
#     beats PYTHONPATH) AND an exported PYTHONPATH (for spawned interpreters) are
#     set, because each alone leaves a class of test importing the MAIN checkout
#   - refuses unless the uv that built the venv (the "uv =" line of its
#     pyvenv.cfg) is the version every setup-uv step under .github/workflows
#     resolves to: a venv built by another uv certified a tree that CI then
#     failed. An unreadable pyvenv.cfg, a venv not built by uv, or no setup-uv
#     step refuses too
#   - counts sibling pytest processes on this box from /proc (never a pgrep
#     pattern) and caps workers at 8 unless --workers is given
#   - opt-in box sharing, all off by default: --lock PATH runs every stage under
#     `flock PATH`, so the gate queues behind other runs that take the same lock
#     instead of racing them (a missing PATH refuses; it is never created);
#     --cores LIST runs every stage under `taskset -c LIST`. Take the values from
#     whatever governs the box you are on; this script names no box of its own
#   - records HEAD + a hash of the working-tree state before the run, samples
#     it every 5 s while each stage runs, and checks it after: a run during
#     which the tree moved is NOT evidence and is marked frozen=NO even if the
#     change was reverted before the end (a change shorter than one sampling
#     interval can still slip through; the digest covers tracked content and
#     untracked NAMES, not ignored files)
#
# Output: one directory per run under --log-dir (default
# $ELSPETH_GATE_LOG_DIR or $HOME/.pt/gates; never /tmp, which is RAM-backed),
# containing
#   preflight.txt · <stage>.log · <stage>-<ordinal>.exit (observed stage rc)
#   <stage>-junit.xml (the complete per-test record; logs are -q -rfE) ·
#   summary.txt · driver.exit · .done (last, driver terminal receipt only; read
#   stage exit and frozen status before qualifying a run) · run.pid (--detach)
# TMPDIR is exported as <run-dir>/tmp and each pytest stage uses
# <run-dir>/bt-<stage> as --basetemp; a stage's basetemp is deleted when the stage
# exits 0, and tmp/ when the whole run passes.
# Nothing is ever piped through tail; read summary.txt, then the logs.
#
# Usage:
#   scripts/full-suite-gate.sh                                   # plan only
#   scripts/full-suite-gate.sh --execute                         # foreground
#   scripts/full-suite-gate.sh --execute --lock <box lock> --cores 8-19 --workers 8
#   scripts/full-suite-gate.sh --execute --detach                # outlives the session; prints the wait
#   scripts/full-suite-gate.sh --execute --stages ruff,mypy,contracts,lints,pytest
#   scripts/full-suite-gate.sh --execute --stages testcontainer
#   scripts/full-suite-gate.sh --execute --stages timing
#   scripts/full-suite-gate.sh --execute --root .claude/worktrees/<name> --log-dir "$S/gate"
#
# Options:
#   --execute            run the stages (default: print the plan)
#   --detach             with --execute: run under setsid nohup and return immediately;
#                        writes <run-dir>/run.pid for scripts/stop-run --pidfile
#   --lock PATH          run each stage under `flock PATH` (default: no lock)
#   --cores LIST         run each stage under `taskset -c LIST` (default: unpinned)
#   --stages LIST        see above (default: ruff,pytest)
#   --workers N          pytest stage workers (default 12; 8 if siblings)
#   --local-shards COUNT split the ordinary pytest selection by file into COUNT
#                        local shards, running up to --workers at once instead of
#                        xdist. Both numbers must be positive integers. Incompatible
#                        with --pytest-args. Per-shard records stay in pytest-shards/
#                        alongside the combined pytest-junit.xml.
#   --root DIR           tree to gate (default: the git toplevel of the cwd)
#                        --root is resolved physically (symlinks resolved,
#                        like realpath)
#   --log-dir DIR        parent directory for run directories
#   --lints-strict       make a non-zero elspeth-lints exit fatal
#   --pytest-args "..."  extra arguments appended to the pytest stage
#   -h, --help
#
# Exit codes:  0 every fatal stage passed and the tree stayed frozen
#              1 a fatal stage failed, or the tree moved during the run
#              2 preflight refused, or usage error
#              (with --detach the parent exits 0 once the child is launched; the
#               child's code is the RESULT line in summary.txt)

set -euo pipefail

EXECUTE=0; DETACH=0; STAGES="ruff,pytest"; WORKERS=""; ROOT=""; LOG_DIR=""; LINTS_STRICT=0; PYTEST_ARGS=""; RUN_DIR=""
LOCK=""; CORES=""; LOCAL_SHARDS=""
usage() { sed -n '2,/^set -euo/p' "$0" | sed '$d' | sed 's/^# \{0,1\}//'; }
ORIG_ARGS=("$@")
# Absolute path to this script: --detach re-executes it AFTER `cd "$ROOT"`, and a
# relative $0 then points at a file the target tree may not have (it did not).
SELF="$(CDPATH= cd -P -- "$(dirname "$0")" && pwd -P)/$(basename "$0")"
while [ $# -gt 0 ]; do
    case "$1" in
        --execute) EXECUTE=1 ;;
        --detach) DETACH=1 ;;
        --stages) STAGES="${2:?}"; shift ;;
        --workers) WORKERS="${2:?}"; shift ;;
        --local-shards)
            if [[ ! ${2:-} =~ ^[1-9][0-9]*$ ]]; then
                echo "--local-shards requires a positive integer count" >&2
                exit 2
            fi
            LOCAL_SHARDS="$2"; shift ;;
        --root) ROOT="${2:?}"; shift ;;
        --log-dir) LOG_DIR="${2:?}"; shift ;;
        --lints-strict) LINTS_STRICT=1 ;;
        --pytest-args) PYTEST_ARGS="${2:?}"; shift ;;
        --lock) LOCK="${2:?--lock needs a path}"; shift ;;
        --cores) CORES="${2:?--cores needs a cpu list}"; shift ;;
        --run-dir) RUN_DIR="${2:?}"; shift ;;      # internal: the detached child reuses the parent's dir
        -h|--help) usage; exit 0 ;;
        *) echo "unknown option: $1" >&2; usage >&2; exit 2 ;;
    esac; shift
done

if [ -n "$LOCAL_SHARDS" ]; then
    if [ -n "$PYTEST_ARGS" ]; then
        echo "--local-shards cannot be combined with --pytest-args" >&2
        exit 2
    fi
    if [[ -n "$WORKERS" && ! $WORKERS =~ ^[1-9][0-9]*$ ]]; then
        echo "--local-shards requires a positive integer --workers value" >&2
        exit 2
    fi
fi

# --- resolve the tree --------------------------------------------------------
say() { printf '%s\n' "$*"; }
# Pytest expands variables in JUnit paths, and provenance uses newline-delimited paths.
refuse_unsafe_path() {
    if [[ "$1" == *'$'* || "$1" == *$'\n'* ]]; then
        say "REFUSED     : the $2 path contains a '\$' or a newline, which the stage commands can't carry safely. Use a $2 path without them."
        exit 2
    fi
}

# Keep path newlines through command substitution and remove only the output delimiter.
if [ -z "$ROOT" ]; then
    ROOT="$(git rev-parse --show-toplevel 2>/dev/null && printf x)" || { echo "not in a git tree; pass --root" >&2; exit 2; }
    ROOT="${ROOT%x}"
    ROOT="${ROOT%$'\n'}"
fi
requested_root="$ROOT"
ROOT="$(CDPATH= cd -P -- "$ROOT" >/dev/null && pwd -P && printf x)" || { printf 'cannot enter --root %s\n' "$requested_root" >&2; exit 2; }
ROOT="${ROOT%x}"
ROOT="${ROOT%$'\n'}"
refuse_unsafe_path "$ROOT" checkout

LOG_DIR="${LOG_DIR:-${ELSPETH_GATE_LOG_DIR:-$HOME/.pt/gates}}"
refuse_unsafe_path "$LOG_DIR" "log directory"
refuse_unsafe_path "$RUN_DIR" "run directory"

cd "$ROOT"
[ -f pyproject.toml ] && [ -d src/elspeth ] || { echo "$ROOT is not an ELSPETH tree" >&2; exit 2; }
PY="$ROOT/.venv/bin/python"
TREE_NAME="$(basename "$ROOT")"

IFS=',' read -r -a STAGE_LIST <<<"$STAGES"
for s in "${STAGE_LIST[@]}"; do
    case "$s" in ruff|mypy|contracts|lints|pytest|timing|testcontainer) ;; *) echo "unknown stage: $s" >&2; exit 2 ;; esac
done
has_stage() { local s; for s in "${STAGE_LIST[@]}"; do [ "$s" = "$1" ] && return 0; done; return 1; }

# --- preflight ---------------------------------------------------------------
REFUSE=0
PRE=""
pre() { PRE+="$*"$'\n'; say "$*"; }

pre "tree        : $ROOT"
pre "HEAD        : $(git rev-parse HEAD)  ($(git branch --show-current || true))"
pre "stages      : $STAGES"
pre "log dir     : $LOG_DIR"

if [ -n "${ELSPETH_JUDGE_METADATA_HMAC_KEY:-}" ]; then
    pre "REFUSED     : ELSPETH_JUDGE_METADATA_HMAC_KEY is set in this shell ([O1]); results here are not the keyless corpus"
    REFUSE=1
fi
if [ ! -x "$PY" ]; then
    pre "REFUSED     : no $PY — link the venv: scripts/worktree-cleanup.sh --link-venv --path '$ROOT'"
    REFUSE=1
else
    export PYTHONPATH="$ROOT/src:$ROOT/elspeth-lints/src"
    PROV="$("$PY" -c 'import elspeth, elspeth_lints; print(elspeth.__file__); print(elspeth_lints.__file__)' 2>&1 || true)"
    E_FILE="$(sed -n 1p <<<"$PROV")"; L_FILE="$(sed -n 2p <<<"$PROV")"
    if [[ "$E_FILE" == "$ROOT/src/"* && "$L_FILE" == "$ROOT/elspeth-lints/src/"* ]]; then
        pre "provenance  : elspeth -> $E_FILE"
        pre "              elspeth_lints -> $L_FILE"
    else
        pre "REFUSED     : imports resolve outside this tree: $(tr '\n' ' ' <<<"$PROV")"
        REFUSE=1
    fi
fi

# uv toolchain: the venv must be built by the uv that CI installs (see the header).
# The workflows are parsed as YAML; ${{ env.NAME }} resolves against the job's and
# the workflow's env, as the supply-chain test resolves it.
if [ -x "$PY" ]; then
    UVRC=0
    UVCHK="$("$PY" -I - "$ROOT" 2>&1 <<'PYUV'
import os
import re
import sys

import yaml

root = sys.argv[1]
venv = os.path.realpath(os.path.join(root, ".venv"))
try:
    with open(os.path.join(venv, "pyvenv.cfg"), encoding="utf-8") as f:
        cfg = f.read()
except OSError as exc:
    sys.exit(f"cannot read {venv}/pyvenv.cfg: {exc}")
built_by = re.search(r"^uv = (\S+)$", cfg, re.M)
if built_by is None:
    sys.exit(f"{venv}/pyvenv.cfg records no uv version: the venv was not built by uv")
pins = []
workflows = os.path.join(root, ".github", "workflows")
# os.listdir, not glob: a checkout path with [ or ] would be read as a glob pattern and match nothing.
names = sorted(n for n in os.listdir(workflows) if n.endswith((".yml", ".yaml"))) if os.path.isdir(workflows) else []
for path in (os.path.join(workflows, n) for n in names):
    with open(path, encoding="utf-8") as f:
        workflow = yaml.safe_load(f) or {}
    workflow_env = workflow.get("env") or {}
    for name, job in (workflow.get("jobs") or {}).items():
        env = {**workflow_env, **(job.get("env") or {})}
        for step in job.get("steps") or []:
            if not str(step.get("uses", "")).startswith("astral-sh/setup-uv@"):
                continue
            requested = str((step.get("with") or {}).get("version", ""))
            ref = re.fullmatch(r"\$\{\{\s*env\.([A-Za-z0-9_]+)\s*\}\}", requested)
            pins.append((os.path.basename(path), name, str(env.get(ref[1], "")) if ref else requested))
if not pins:
    sys.exit("no setup-uv step under .github/workflows")
mismatched = [p for p in pins if p[2] != built_by[1]]
if mismatched:
    shown = "; ".join(f"{f}:{j}={v or 'unset'}" for f, j, v in mismatched[:5])
    ci = sorted({v for _, _, v in pins if v})
    sys.exit(
        f"the venv was built by uv {built_by[1]}, but {len(mismatched)} of {len(pins)} setup-uv steps resolve otherwise: {shown}. "
        f"Rebuild the venv with the uv CI installs ({', '.join(ci) or 'none pinned'}), or align the workflow pins"
    )
print(f"venv built by uv {built_by[1]} = all {len(pins)} setup-uv steps")
PYUV
)" || UVRC=$?
    if [ "$UVRC" = 0 ]; then
        pre "uv toolchain: $UVCHK"
    else
        pre "REFUSED     : uv toolchain: $(tr '\n' ' ' <<<"$UVCHK")"
        REFUSE=1
    fi
fi

# Sibling suites: python INTERPRETERS on the box running pytest (argv[0] is a
# python or pytest binary and the argv mentions pytest), with cwd read from /proc.
# Wrapper shells and sandboxes whose argv merely quotes a pytest command are not
# counted. Our own run has not started, so every hit is a sibling. A process that
# exits mid-scan is skipped silently (cat's stderr is dropped, not the shell's).
SIBLINGS=""
for d in /proc/[0-9]*; do
    pid="${d#/proc/}"; [ "$pid" = "$$" ] && continue
    cmd="$(cat "$d/cmdline" 2>/dev/null | tr '\0' ' ' || true)"
    [ -n "$cmd" ] || continue
    argv0="$(basename -- "${cmd%% *}")"   # -- : a login shell's argv[0] is "-bash"
    case "$argv0" in python*|pytest) ;; *) continue ;; esac
    case "$cmd" in *pytest*) SIBLINGS+="  pid $pid cwd $(readlink "$d/cwd" 2>/dev/null || echo '?') :: ${cmd:0:90}"$'\n' ;; esac
done
N_SIB=0; [ -n "$SIBLINGS" ] && N_SIB="$(grep -c . <<<"$SIBLINGS")"

# Opt-in box sharing. Nothing here names a box: the caller passes its lock and cores.
STAGE_PREFIX=()
if [ -n "$LOCK" ]; then
    if [ -f "$LOCK" ]; then
        STAGE_PREFIX+=(flock "$LOCK")
        pre "lock        : $LOCK (each stage waits for it)"
    else
        pre "REFUSED     : lock $LOCK does not exist (refusing to create it: a missing lock means the wrong path)"
        REFUSE=1
    fi
fi
if [ -n "$CORES" ]; then
    if taskset -c "$CORES" true 2>/dev/null; then
        STAGE_PREFIX+=(taskset -c "$CORES")
        pre "cores       : $CORES"
    else
        pre "REFUSED     : --cores $CORES is not a usable cpu list on this host"
        REFUSE=1
    fi
fi
if [ -z "$WORKERS" ]; then
    if [ "$N_SIB" -gt 0 ]; then WORKERS=8; else WORKERS=12; fi
fi
pre "siblings    : $N_SIB pytest process(es) already on this box -> workers=$WORKERS"
[ -n "$SIBLINGS" ] && pre "$SIBLINGS"

if has_stage testcontainer; then
    if docker info >/dev/null 2>&1; then pre "docker      : reachable"; else pre "REFUSED     : testcontainer stage requested but docker is not reachable"; REFUSE=1; fi
    [ "$N_SIB" -gt 0 ] && pre "WARNING     : a testcontainer run beside another suite records contention as failures; serialise on the box first"
fi
if has_stage timing; then
    [ "$N_SIB" -gt 0 ] && pre "WARNING     : a timing run beside another suite records contention as failures; serialise on the box first"
fi

tree_state() {
    # HEAD plus a digest of the working-tree state: every status line (tracked
    # changes, untracked files listed one by one) and the sha256 of each such
    # file's current content. Ignored files are not covered. No `git diff` is
    # used: `--no-optional-locks` stops `git status` from rewriting the index
    # but does NOT stop `git diff`, which refreshes the stat cache on every call
    # (measured on git 2.43: 10/10 rewrites), and this runs every 5 s inside a
    # tree other lanes may be working in. A path containing a newline or a
    # double quote is only covered by its status line.
    local st head file_hashes digest row code path hash_line
    st="$(git --no-optional-locks status --porcelain -uall)" || return 1
    head="$(git rev-parse HEAD)" || return 1
    file_hashes=""
    if [ -n "$st" ]; then
        while IFS= read -r row; do
            [ -n "$row" ] || continue
            code="${row:0:2}"
            path="$(awk '{print $NF}' <<<"$row")" || return 1
            # These exact porcelain states describe a tracked path deleted
            # from the worktree. Its status line is evidence; no file remains
            # to hash. Every other missing path remains a failed sample.
            case "$code" in
                'D '|' D'|'MD')
                    [ ! -e "$path" ] && [ ! -L "$path" ] || return 1
                    continue ;;
            esac
            hash_line="$(sha256sum -- "$path")" || return 1
            file_hashes+="$hash_line"$'\n'
        done <<<"$st"
    fi
    digest="$( { printf '%s\n' "$st"; printf '%s' "$file_hashes"; } | sha256sum)" || return 1
    printf '%s %s\n' "$head" "${digest:0:16}"
}
if BEFORE="$(tree_state)"; then
    pre "tree state  : $BEFORE  (HEAD + sha256 of status+diff; must match after the run)"
else
    BEFORE="UNKNOWN"
    pre "REFUSED     : initial tree-state sample failed; source freeze cannot be proved"
    REFUSE=1
fi
if DIRTY_N="$(git --no-optional-locks status --porcelain | wc -l)"; then
    [ "$DIRTY_N" -gt 0 ] && pre "note        : $DIRTY_N uncommitted path(s); the measurement is of the WORKING TREE, not of HEAD"
else
    pre "REFUSED     : working-tree status failed during preflight"
    REFUSE=1
fi

# --- the commands ------------------------------------------------------------
RUFF_PATHS=(src/ tests/ scripts/ examples/ elspeth-lints/src/)
qROOT=$(printf %q "$ROOT")
qPY=$(printf %q "$PY")
# Keep one -o argument for Bash, with separately quoted paths for pytest's shlex.split.
pytest_root=${ROOT//\'/\'\\\'\'}
qPythonpath=$(printf %q "pythonpath='$pytest_root/src' '$pytest_root/elspeth-lints/src'")
declare -A CMD_OF=()
CMD_OF[ruff]="$qROOT/.venv/bin/ruff check ${RUFF_PATHS[*]} && $qROOT/.venv/bin/ruff format --check ${RUFF_PATHS[*]}"
CMD_OF[mypy]="$qROOT/.venv/bin/mypy src/ elspeth-lints/src/"
CMD_OF[contracts]="if ! census_base=\$(git merge-base HEAD refs/remotes/origin/main 2>/dev/null) || [ -z \"\$census_base\" ]; then "\
"echo 'Cannot resolve census base with git merge-base HEAD refs/remotes/origin/main' >&2; exit 1; fi; "\
"$qPY scripts/check_contracts.py --census-base \"\$census_base\" && $qPY scripts/cicd/generate_skill_inventory.py --check"
CMD_OF[lints]="ELSPETH_JUDGE_METADATA_SIGNATURE_VERIFY_MODE=shape-only-when-key-missing $qPY -m elspeth_lints.core.cli check --rules all --root src/elspeth"
# CI's timing-job expression, verbatim (tests/unit/scripts/test_full_suite_gate_execute.py pins it to ci.yaml).
TIMING_MARKERS="not slow and not stress and not performance and not testcontainer and not live_provider and timing_sensitive"
if [ -n "$LOCAL_SHARDS" ]; then
    CMD_OF[pytest]="$qPY -m scripts.local_pytest_shards --workers $WORKERS --shards $LOCAL_SHARDS --run-dir <run-dir>"
else
    CMD_OF[pytest]="$qPY -m pytest -p no:dotenv tests/ -n $WORKERS -o $qPythonpath -q -rfE --basetemp=<run-dir>/bt-pytest --junitxml=<run-dir>/pytest-junit.xml $PYTEST_ARGS"
fi
CMD_OF[timing]="$qPY -m pytest -p no:dotenv tests/ -m '$TIMING_MARKERS' -n 0 -o $qPythonpath -q -rfE --basetemp=<run-dir>/bt-timing --junitxml=<run-dir>/timing-junit.xml"
CMD_OF[testcontainer]="$qPY -m pytest -p no:dotenv tests/ -m testcontainer -n 0 -o $qPythonpath -q -rfE --basetemp=<run-dir>/bt-testcontainer --junitxml=<run-dir>/testcontainer-junit.xml"

say
say "commands (PYTHONPATH=$ROOT/src:$ROOT/elspeth-lints/src and TMPDIR=<run-dir>/tmp exported for every stage):"
[ "${#STAGE_PREFIX[@]}" -gt 0 ] && say "  every stage runs under: ${STAGE_PREFIX[*]}"
for s in "${STAGE_LIST[@]}"; do say "  [$s] ${CMD_OF[$s]}"; done
say

if [ "$REFUSE" = 1 ]; then say "preflight REFUSED; nothing run"; exit 2; fi
if [ "$EXECUTE" = 0 ]; then
    say "dry-run: nothing run. Re-run with --execute (as a background task from an agent shell; --detach only if it must outlive the session)."
    exit 0
fi

# --- run directory -----------------------------------------------------------
if [ -z "$RUN_DIR" ]; then
    RUN_DIR="$LOG_DIR/$(date -u +%Y%m%dT%H%M%SZ)-$TREE_NAME-$$"
    mkdir -p "$RUN_DIR"
    printf '%s' "$PRE" >"$RUN_DIR/preflight.txt"
fi
SUMMARY="$RUN_DIR/summary.txt"
mkdir -p "$RUN_DIR/tmp"
export TMPDIR="$RUN_DIR/tmp"

# --- detach: re-exec ourselves in a fresh session and return ------------------
if [ "$DETACH" = 1 ]; then
    CHILD_ARGS=()
    for a in "${ORIG_ARGS[@]}"; do [ "$a" = "--detach" ] || CHILD_ARGS+=("$a"); done
    # A harness teardown kills the caller's process group; setsid puts the run in
    # its own so it survives. nohup + redirected stdio so nothing holds the tty.
    setsid nohup "$SELF" "${CHILD_ARGS[@]}" --root "$ROOT" --run-dir "$RUN_DIR" --workers "$WORKERS" \
        >"$RUN_DIR/driver.log" 2>&1 </dev/null &
    CHILD=$!
    echo "$CHILD" >"$RUN_DIR/pid"
    # setsid from a non-interactive shell execs in place, so the child leads its
    # own process group: pgid == pid. This is the scripts/stop-run pidfile format.
    CHILD_STAT="$(cat "/proc/$CHILD/stat" 2>/dev/null || true)"
    if [ -n "$CHILD_STAT" ]; then
        CHILD_START="$(awk '{print $20}' <<<"${CHILD_STAT##*) }")"
        printf 'pid=%s\npgid=%s\nstarttime=%s\ncwd=%s\n' "$CHILD" "$CHILD" "$CHILD_START" "$ROOT" >"$RUN_DIR/run.pid"
    fi
    say "detached    : pid $CHILD  run dir $RUN_DIR"
    say "wait with   : scripts/wait-for --file $RUN_DIR/.done --max-wait 8h   (as a background task), then read $RUN_DIR/summary.txt"
    say "stop ONLY   : scripts/stop-run --pidfile $RUN_DIR/run.pid   (signals this run's own process group, nothing else)"
    exit 0
fi

# --- execute -----------------------------------------------------------------
note() { printf '%s\n' "$*" | tee -a "$SUMMARY"; }
RESULT=0
MONITOR_FAILED=0
STAGE_SEQ=0
CURRENT_STAGE="none"
CURRENT_PHASE="setup"
OBSERVED_STAGE_RC="UNKNOWN"
TERMINAL_REASON="EXIT"
CURRENT_WATCH_PID=""
CURRENT_WATCH_STOP=""
CURRENT_MONITOR="UNKNOWN"

record_cleanup_pending() {
    # A nonterminal observation before any watcher wait. It is not a child
    # completion, a clean freeze, or a substitute for driver.exit.
    printf 'cleanup_pending=1 phase=%s stage=%s stage_exit=%s watcher_pid=%s\n' \
        "$CURRENT_PHASE" "$CURRENT_STAGE" "$OBSERVED_STAGE_RC" "$CURRENT_WATCH_PID" \
        >"$RUN_DIR/driver.cleanup-pending" || true
}

record_driver_exit() {
    local observed_rc="$1" driver_rc="$1" line summary_ok=0 marker_ok=0 watch_rc
    trap - EXIT ERR INT TERM
    record_cleanup_pending
    # Cooperative stop only: a shell-only signal during a nested source scan
    # would not prove that its descendants were joined.
    if [ -n "$CURRENT_WATCH_PID" ]; then
        if ! : >"$CURRENT_WATCH_STOP"; then
            CURRENT_MONITOR="UNKNOWN"
            printf 'could not request watcher stop; cleanup remains pending\n' >&2
        fi
        if wait "$CURRENT_WATCH_PID"; then watch_rc=0; else watch_rc=$?; fi
        [ "$watch_rc" = 0 ] || CURRENT_MONITOR="UNKNOWN"
    fi
    line="driver_exit=$observed_rc reason=$TERMINAL_REASON phase=$CURRENT_PHASE stage=$CURRENT_STAGE stage_exit=$OBSERVED_STAGE_RC freeze_monitor=$CURRENT_MONITOR"
    if printf '%s\n' "$line" >>"$SUMMARY"; then
        summary_ok=1
    else
        driver_rc=1
        printf 'could not append terminal summary: %s\n' "$line" >&2
    fi
    line="driver_exit=UNKNOWN observed_exit=$observed_rc summary_write=$summary_ok marker_write=pending reason=$TERMINAL_REASON phase=$CURRENT_PHASE stage=$CURRENT_STAGE stage_exit=$OBSERVED_STAGE_RC freeze_monitor=$CURRENT_MONITOR"
    if printf '%s\n' "$line" >"$RUN_DIR/driver.exit"; then
        # Prepare a regular marker privately, then publish it only after the
        # final independent driver receipt has been written successfully.
        if [ ! -e "$RUN_DIR/.done.pending" ] && [ ! -L "$RUN_DIR/.done.pending" ] &&
           printf 'driver_receipt_complete=1\n' >"$RUN_DIR/.done.pending" &&
           [ -f "$RUN_DIR/.done.pending" ] && [ ! -L "$RUN_DIR/.done.pending" ]; then
            line="driver_exit=$driver_rc observed_exit=$observed_rc summary_write=$summary_ok marker_write=1 reason=$TERMINAL_REASON phase=$CURRENT_PHASE stage=$CURRENT_STAGE stage_exit=$OBSERVED_STAGE_RC freeze_monitor=$CURRENT_MONITOR"
            if printf '%s\n' "$line" >"$RUN_DIR/driver.exit" &&
               [ ! -e "$RUN_DIR/.done" ] && [ ! -L "$RUN_DIR/.done" ] &&
               mv -T -- "$RUN_DIR/.done.pending" "$RUN_DIR/.done" &&
               [ -f "$RUN_DIR/.done" ] && [ ! -L "$RUN_DIR/.done" ]; then
                marker_ok=1
            fi
        fi
        if [ "$marker_ok" = 0 ]; then
            driver_rc=1
            line="driver_exit=1 observed_exit=$observed_rc summary_write=$summary_ok marker_write=0 reason=$TERMINAL_REASON phase=$CURRENT_PHASE stage=$CURRENT_STAGE stage_exit=$OBSERVED_STAGE_RC freeze_monitor=$CURRENT_MONITOR"
            printf '%s\n' "$line" >"$RUN_DIR/driver.exit" || true
            [ "$summary_ok" = 0 ] || printf 'driver_marker_failed=1 actual_exit=1\n' >>"$SUMMARY" || true
            rm -f -- "$RUN_DIR/.done.pending" 2>/dev/null || true
            printf 'could not publish complete driver marker: %s\n' "$line" >&2
        fi
    else
        driver_rc=1
        printf 'could not persist independent driver receipt: %s\n' "$line" >&2
        [ "$summary_ok" = 0 ] || printf 'driver_receipt_failed=1 actual_exit=1\n' >>"$SUMMARY" || true
    fi
    # A failed sink changes the real driver exit. The original observed exit
    # stays visible in the independent receipt when that sink remains usable.
    if [ "$driver_rc" != "$observed_rc" ]; then exit "$driver_rc"; fi
}
set -E
trap 'TERMINAL_REASON="ERR"' ERR
trap 'TERMINAL_REASON="SIGINT"; exit 130' INT
trap 'TERMINAL_REASON="SIGTERM"; exit 143' TERM
trap 'record_driver_exit "$?"' EXIT
: >"$SUMMARY"
note "run_dir=$RUN_DIR"
note "tree=$ROOT head=$(git rev-parse HEAD) before=$BEFORE"

run_stage() { # run_stage <name> <fatal 0|1> <command string>
    local name="$1" fatal="$2" cmd="$3" log="$RUN_DIR/$1.log" t0 t1 rc watch_rc monitor attempt
    local watch_ready watch_stop watch_done stage_exit_file
    STAGE_SEQ=$((STAGE_SEQ + 1))
    watch_ready="$RUN_DIR/.watch-$name-$STAGE_SEQ.ready"
    watch_stop="$RUN_DIR/.watch-$name-$STAGE_SEQ.stop"
    watch_done="$RUN_DIR/.watch-$name-$STAGE_SEQ.done"
    stage_exit_file="$RUN_DIR/$name-$STAGE_SEQ.exit"
    CURRENT_STAGE="$name"
    CURRENT_PHASE="stage"
    OBSERVED_STAGE_RC="UNKNOWN"
    CURRENT_MONITOR="UNKNOWN"
    t0="$(date +%s)"
    say ">>> [$name] $(date -u +%H:%M:%SZ)  log: $log"
    # Continuous freeze watch: an endpoint-only comparison misses a change that
    # is made and reverted mid-stage. Normal stop is acknowledged by the
    # watcher; a vanished or failed watcher cannot qualify a frozen run.
    ( while :; do
        if s="$(tree_state)"; then :; else
            printf 'source_sample_failed=1 stage=%s\n' "$name" >"$RUN_DIR/.watch-$name-$STAGE_SEQ.error" || true
            exit 4
        fi
        [ "$s" = "$BEFORE" ] || echo "$(date -u +%FT%TZ) stage=$name $s" >>"$RUN_DIR/tree-moved.log"
        : >"$watch_ready"
        [ ! -e "$watch_stop" ] || break
        sleep 5
      done
      : >"$watch_done"
    ) &
    local watch=$!
    CURRENT_WATCH_PID="$watch"
    CURRENT_WATCH_STOP="$watch_stop"
    CURRENT_PHASE="watcher_start"
    for ((attempt = 0; attempt < 100; attempt++)); do
        [ ! -f "$watch_ready" ] || break
        kill -0 "$watch" 2>/dev/null || break
        sleep 0.05
    done
    if [ ! -f "$watch_ready" ]; then
        MONITOR_FAILED=1
        RESULT=1
        CURRENT_MONITOR="UNKNOWN"
        record_cleanup_pending
        : >"$watch_stop"
        if wait "$watch"; then watch_rc=0; else watch_rc=$?; fi
        CURRENT_WATCH_PID=""
        note "freeze_monitor stage=$name status=UNKNOWN reason=no_initial_sample_or_startup_deadline watcher_exit=$watch_rc"
        return 1
    fi
    CURRENT_PHASE="stage"
    if "${STAGE_PREFIX[@]}" bash -c "$cmd" >"$log" 2>&1; then rc=0; else rc=$?; fi
    OBSERVED_STAGE_RC="$rc"
    # A green stage's basetemp is not evidence; a red one is kept for diagnosis.
    [ "$rc" -ne 0 ] || rm -rf -- "$RUN_DIR/bt-$name"
    # Preserve the actual child result before fallible watcher/log cleanup.
    printf '%s\n' "$rc" >"$stage_exit_file"
    t1="$(date +%s)"
    local extra=""
    case "$name" in
        lints)  extra=" findings=$(grep -cE '^[^ ].*:[0-9]+:' "$log" || true)" ;;
        pytest|timing|testcontainer) extra=" $(grep -E '^(=+ )?[0-9]+ (passed|failed|errors?|skipped|deselected|xfailed|xpassed|warnings?)\b.* in [0-9.]+s' "$log" | tail -n 1 | tr -d '=' | sed 's/^ *//; s/ *$//' || true)" ;;
    esac
    note "stage=$name exit=$rc seconds=$((t1 - t0)) fatal=$fatal$extra"
    CURRENT_PHASE="watcher_cleanup"
    record_cleanup_pending
    : >"$watch_stop"
    if wait "$watch"; then watch_rc=0; else watch_rc=$?; fi
    CURRENT_WATCH_PID=""
    if [ "$watch_rc" = 0 ] && [ -f "$watch_ready" ] && [ -f "$watch_done" ]; then
        monitor=healthy
    else
        monitor=UNKNOWN
        MONITOR_FAILED=1
        RESULT=1
    fi
    CURRENT_MONITOR="$monitor"
    note "freeze_monitor stage=$name status=$monitor watcher_exit=$watch_rc"
    if [ "$rc" -ne 0 ] && [ "$fatal" = 1 ]; then RESULT=1; fi
    CURRENT_STAGE="none"
    CURRENT_PHASE="between_stages"
    OBSERVED_STAGE_RC="UNKNOWN"
}

qRunDir=$(printf %q "$RUN_DIR")
for s in "${STAGE_LIST[@]}"; do
    fatal=1; [ "$s" = lints ] && [ "$LINTS_STRICT" = 0 ] && fatal=0
    cmd="${CMD_OF[$s]//<run-dir>/"$qRunDir"}"
    run_stage "$s" "$fatal" "$cmd"
done

CURRENT_PHASE="final_freeze"
if AFTER="$(tree_state)"; then
    FINAL_SAMPLE_OK=1
else
    AFTER="UNKNOWN"
    FINAL_SAMPLE_OK=0
    MONITOR_FAILED=1
    RESULT=1
fi
if [ "$FINAL_SAMPLE_OK" = 0 ]; then
    note "after=UNKNOWN frozen=UNKNOWN — final source-state sample failed; this run is not evidence"
elif [ "$AFTER" = "$BEFORE" ] && [ -s "$RUN_DIR/tree-moved.log" ]; then
    note "after=$AFTER frozen=NO — the tree moved mid-run and was restored ($(grep -c . "$RUN_DIR/tree-moved.log") sample(s) in tree-moved.log); this run is not evidence"
    RESULT=1
elif [ "$AFTER" != "$BEFORE" ]; then
    note "after=$AFTER frozen=NO — the tree moved during the run; this run is not evidence"
    RESULT=1
elif [ "$MONITOR_FAILED" = 1 ]; then
    note "after=$AFTER frozen=UNKNOWN — a stage watcher did not prove its full lifetime"
    RESULT=1
else
    note "after=$AFTER frozen=yes"
fi
if [ "$MONITOR_FAILED" = 1 ]; then
    note "RESULT=INCOMPLETE"
else
    note "RESULT=$([ "$RESULT" = 0 ] && echo PASS || echo FAIL)"
fi
# Temporary files of a passing run are not evidence; keep them when it failed.
if [ "$RESULT" = 0 ] && [ "$MONITOR_FAILED" = 0 ]; then rm -rf -- "$RUN_DIR/tmp"; fi
CURRENT_PHASE="complete"
TERMINAL_REASON="completed"
exit "$RESULT"
