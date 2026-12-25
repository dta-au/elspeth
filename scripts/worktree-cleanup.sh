#!/usr/bin/env bash
# worktree-cleanup.sh — idempotent audit and cleanup of registered git worktrees.
#
# Canonical form of the ad-hoc loop this repo's agents ran hundreds of times:
#   for w in .claude/worktrees/*; do git -C "$w" status --short; ...; git worktree remove ...
# Measured from the session transcripts on 2026-09-09 (54,325 Bash calls):
#   git worktree list 263 · add 238 · remove 191 (58 of them --force) · prune 22
#   ln -s .venv into a worktree 213 · git branch -D 60
#
# What it does — DRY-RUN BY DEFAULT; nothing changes without --execute:
#   1. Enumerates every registered worktree (`git worktree list --porcelain`).
#   2. Classifies each one; the most protective class wins:
#        MAIN       the main checkout                         never touched
#        MISSING    registered but the directory is gone       -> prune
#        LOCKED     `git worktree lock` is set                 keep
#        IN-USE     a live process works inside it or names    keep
#                   it (cwd, command line or PYTHONPATH)
#        DIRTY      uncommitted or untracked files             keep (never discard work)
#        UNKNOWN    `git status` itself failed there           keep (cannot prove clean)
#        PROTECTED  its branch is main, master, release/* or   keep, always: no flag
#                   integration/* (a line's worktree)          (--discard-ignored,
#                                                              --branch) removes it
#        UNMERGED   commits not reachable from --base          keep (work not landed)
#        FRESH      unlisted branch on the first-parent chain   keep (0 ahead)
#        SUPERSEDED branch lacks a merge landing and is listed   -> remove
#                   --superseded file: a recorded human verdict
#                   that integration does the same or better; a
#                   detached worktree is listed by its full HEAD
#        IGNORED    clean and landed, but holds gitignored     keep unless
#                   content beyond caches (.claude/lanes/,     --discard-ignored
#                   .elspeth/, data/, a non-empty .env ...)
#        REMOVABLE  clean, landed, no such content             -> remove
#   3. Reports LANDED-REF for unprotected, unlisted merged branches with no worktree.
#   4. Flags NO-VENV on present worktrees that lack the `.venv` symlink back to
#      the main checkout (AGENTS.md "Worktrees live under .claude/worktrees").
#      A missing link makes subprocess tests fail as ordinary assertion errors;
#      --link-venv repairs it. --link-node-modules links the frontend's
#      src/elspeth/web/frontend/node_modules from the main checkout, only where
#      the worktree's package-lock.json is byte-identical to the main checkout's
#      (without it the browser tests fail as file-not-found).
#
# Safety rules baked in (each one is a past incident):
#   - never `git worktree remove --force` on a present tree: a DIRTY tree is
#     kept, full stop. Untracked files count as dirty; a killed agent may have
#     left finished hunks behind and re-dispatching blind discards them.
#     Gitignored content is NOT in `git status`, and `git worktree remove`
#     deletes it silently, so it is probed separately (`--ignored=matching`):
#     caches (.venv, __pycache__, .pytest_cache, .mypy_cache, .ruff_cache,
#     .hypothesis, .benchmarks, *.egg-info, .coverage) are disregarded, and so is
#     an EMPTY regular file `.env` at the tree root (a test runner creates one so
#     that pytest-dotenv's upward search stops inside the tree; it holds nothing).
#     An ignored directory is also disregarded when it contains only directories
#     and the traversal succeeds. A symlink counts as content.
#     Anything else — lane notes under .claude/lanes/, a local .elspeth/ or data/,
#     a .env with any content, node_modules — keeps the tree as IGNORED until you
#     pass --discard-ignored.
#   - a filter never matches nothing silently: a relative --path is refused (the
#     glob is matched against absolute paths, so it could match nothing), a
#     --path that matches no registered worktree refuses, and a --branch that
#     names neither a worktree's branch nor a LANDED-REF or --superseded branch
#     without a worktree refuses, all before any action runs.
#   - a base that was not chosen (no --base, no elspeth.integrationBranch) is the
#     main checkout's branch; the report says so in a WARNING line, because
#     "landed" then means landed there, not on the integration line.
#   - a `git status` that FAILS in a worktree (broken .git pointer) classifies
#     UNKNOWN, never clean: empty output from a failed command is not evidence.
#   - the ONLY forced removal is of a MISSING registration under --path, where
#     the directory is re-checked to be absent at action time, so nothing can
#     be destroyed; without --path, `git worktree prune` handles them. A
#     repo-wide prune is never run under --path (it would drop other lanes'
#     registrations outside the filter).
#   - A branch is "landed" when its tip is reachable from --base and off the
#     base's first-parent chain. For an alternate --base (e.g. origin/main),
#     the first-parent test assumes landings are merges, as on this repo's
#     integration lines and main. A fast-forward landing shares the FRESH shape
#     with a branch cut from the base. Fast-forward, squash-merged or reimplemented
#     branches need a recorded --superseded verdict to be eligible for cleanup
#     (one `branch<TAB>verified-by<TAB>evidence` line per branch). The tool echoes
#     the verdict when removing a clean worktree or deleting its branch. Every
#     other protection still applies first, including ignored content.
#     A detached worktree is eligible when its HEAD is an ancestor of --base, or
#     when a verdict line names its full HEAD in place of a branch. A verdict for a
#     commit that is no detached worktree's HEAD refuses, and a HEAD that moved
#     after classification is skipped. No ref keeps such a commit after the
#     removal, so the action line prints it.
#     A landed branch with no worktree appears as LANDED-REF unless it is
#     protected or listed in --superseded. Delete it only by naming it with
#     --branch and passing --delete-branches and --execute.
#   - Pushed history is the record of "landed". When the base is a local branch
#     whose origin copy (refs/remotes/origin/<branch>) exists and lacks some of
#     its commits,
#     "landed" also requires ancestry of that origin copy: an unpushed merge on
#     the local line can be dropped by a later reset of the line. The report
#     names it in a "base (pushed)" line, and UNMERGED counts the commits
#     beyond origin's copy. With no origin copy, the local rule stands alone.
#   - protected branches (main, master, release/*, integration/*) are never
#     deleted, landed, listed or not, and a worktree that has one checked out is
#     never removed: it classifies PROTECTED ahead of the landed and ignored
#     tests, so neither --discard-ignored nor --branch can make it REMOVABLE.
#   - IN-USE is decided from what each process says of itself in /proc/<pid>, its
#     cwd, its command line and its PYTHONPATH, never from a pgrep pattern: every
#     session invokes the same .venv python, so a pattern matches siblings. A test
#     run often works from another directory and names the tree only as an argument
#     or on PYTHONPATH. This script and its callers name the tree in --path, so for
#     them only the cwd counts. A tree that a waiting script names only in its own
#     text cannot be seen: hold it with `git worktree lock`.
#   - --delete-branches acts on the branch of a selected REMOVABLE or SUPERSEDED
#     worktree, and on branch-only LANDED-REF and --superseded entries named by
#     --branch.
#   - executing with --delete-branches requires --branch or --path. An unfiltered
#     dry run previews worktree actions and reports that branch deletion needs a filter.
#   - --branch NAME (repeatable) limits EVERY action, worktree and branch alike,
#     to the named branches: an unnamed REMOVABLE worktree, an unnamed MISSING
#     registration and an unnamed branch-only ref are all left alone. Under
#     --path a branch with no worktree is skipped (the path filter cannot name
#     it); use --branch without --path.
#   - IN-USE is re-checked immediately before each removal, not only at
#     classification time.
#   - Removing a worktree unlinks its .venv symlink; the main checkout's .venv is
#     never followed. This script never runs `uv pip install` anywhere.
#   - every read goes through `git --no-optional-locks`, so the dry run does not
#     rewrite any worktree's index stat-cache; it changes nothing on disk.
#
# Usage:
#   scripts/worktree-cleanup.sh                     # report only
#   scripts/worktree-cleanup.sh --execute           # prune MISSING, remove REMOVABLE
#   scripts/worktree-cleanup.sh --execute --delete-branches --path '*/p4-*'
#   scripts/worktree-cleanup.sh --execute --link-venv   # ONLY link .venv; removes nothing
#   scripts/worktree-cleanup.sh --execute --link-node-modules --branch fix/x   # ONLY link frontend deps
#   scripts/worktree-cleanup.sh --path '*/p4-*'     # restrict to matching paths
#   scripts/worktree-cleanup.sh --branch fix/x --branch fix/y   # restrict to these branches
#   scripts/worktree-cleanup.sh --branch fix/fresh  # a FRESH worktree stays in place
#   scripts/worktree-cleanup.sh --branch fix/merged --delete-branches --execute   # delete a named LANDED-REF
#   scripts/worktree-cleanup.sh --base origin/main  # "landed" relative to another ref
#   scripts/worktree-cleanup.sh --superseded verdicts.tsv --delete-branches --branch fix/x --execute
#
# Options:
#   --execute            perform the actions (default: print them)
#   --base REF           ref that defines "landed" (default: the branch named by
#                        `git config elspeth.integrationBranch` when it is set and
#                        exists, else the branch the MAIN checkout has checked out;
#                        required if that is detached)
#   --superseded FILE    verdict file, one `branch<TAB>verified-by<TAB>evidence`
#                        line per branch (# comments and blank lines allowed); the
#                        full HEAD commit in place of the branch names a detached
#                        worktree. A malformed line, an unknown or protected branch,
#                        or a commit that no detached worktree is at refuses
#   --path GLOB          only consider worktrees whose absolute path matches GLOB
#                        (GLOB must start with / or *; a relative one is refused)
#   --branch NAME        select worktrees on branch NAME or a LANDED-REF or
#                        --superseded branch NAME without a worktree; repeatable;
#                        every NAME must be a local branch
#   --delete-branches    delete branches of removed REMOVABLE or SUPERSEDED
#                        worktrees and named LANDED-REF or --superseded branches
#                        with no worktree. Requires --branch or --path with --execute
#   --discard-ignored    treat IGNORED worktrees as REMOVABLE (their gitignored
#                        content is deleted with them)
#   --link-venv          repair-only mode: create the missing .venv symlink in
#                        NO-VENV worktrees and do nothing else (no prune, no
#                        removal, no branch deletion); refused together with
#                        --delete-branches, --discard-ignored or --superseded
#   --link-node-modules  repair-only mode (combinable with --link-venv): symlink
#                        $MAIN/src/elspeth/web/frontend/node_modules into each
#                        selected worktree that has a frontend package.json and
#                        no node_modules (a dangling link is replaced). Refused
#                        (exit 2, nothing done) when any such worktree's
#                        package-lock.json is not byte-identical to the main
#                        checkout's, when a worktree's existing link sits beside
#                        a different lock, or when the main checkout has no
#                        node_modules directory. An existing node_modules
#                        directory is never touched. Narrow with --path/--branch.
#   --quiet              print only actions and the summary, omitting the worktree and LANDED-REF reports
#   -h, --help
#
# Exit codes:
#   0  report printed (dry-run) or every requested action succeeded
#   1  at least one action failed (the rest were still attempted)
#   2  usage error or preconditions not met (including a filter that matches nothing,
#      and a --link-node-modules lock mismatch)
#   3  could not read the history, worktrees or refs needed for classification
#
# Idempotent: a second run after --execute finds nothing MISSING or REMOVABLE.
# A FILTERED rerun is the exception by design: once --path's worktree or
# --branch's branch is gone, the same command exits 2 ("matches nothing" / "no
# local branch"), because a filter that matches nothing is refused, never read
# as "nothing to do".

set -euo pipefail

EXECUTE=0
BASE=""
SUPERSEDED_FILE=""
PATH_GLOB=""
DELETE_BRANCHES=0
DISCARD_IGNORED=0
LINK_VENV=0
LINK_NODE=0
QUIET=0
declare -A BRANCH_FILTER=()

usage() { sed -n '2,/^set -euo/p' "$0" | sed '$d' | sed 's/^# \{0,1\}//'; }

while [ $# -gt 0 ]; do
    case "$1" in
        --execute) EXECUTE=1 ;;
        --base) BASE="${2:?--base needs a ref}"; shift ;;
        --path) PATH_GLOB="${2:?--path needs a glob}"; shift ;;
        --branch) BRANCH_FILTER["${2:?--branch needs a branch name}"]=1; shift ;;
        --superseded) SUPERSEDED_FILE="${2:?--superseded needs a file}"; shift ;;
        --delete-branches) DELETE_BRANCHES=1 ;;
        --discard-ignored) DISCARD_IGNORED=1 ;;
        --link-venv) LINK_VENV=1 ;;
        --link-node-modules) LINK_NODE=1 ;;
        --quiet) QUIET=1 ;;
        -h|--help) usage; exit 0 ;;
        *) echo "unknown option: $1" >&2; usage >&2; exit 2 ;;
    esac
    shift
done

# --link-venv is a repair-only mode: it never removes anything. A request that
# also names a removal option is refused rather than half-honoured.
if { [ "$LINK_VENV" = 1 ] || [ "$LINK_NODE" = 1 ]; } && { [ "$DELETE_BRANCHES" = 1 ] || [ "$DISCARD_IGNORED" = 1 ] || [ -n "$SUPERSEDED_FILE" ]; }; then
    echo "--link-venv and --link-node-modules repair links only: a repair run removes nothing; run removal (--delete-branches, --discard-ignored, --superseded) separately" >&2
    exit 2
fi
FRONTEND=src/elspeth/web/frontend

# The glob is matched against ABSOLUTE worktree paths, so a relative one such as
# `.claude/worktrees/x` could only ever match nothing — a filtered run that looks
# like "nothing to do". Refuse it rather than guess what it was relative to.
case "$PATH_GLOB" in
    ""|/*|\**) ;;
    *) echo "--path '$PATH_GLOB' is relative; the glob is matched against absolute worktree paths, so give an absolute glob or start it with '*' (e.g. '*/$PATH_GLOB')" >&2
       exit 2 ;;
esac
FILTERED=0
{ [ -n "$PATH_GLOB" ] || [ ${#BRANCH_FILTER[@]} -gt 0 ]; } && FILTERED=1
if [ "$EXECUTE" = 1 ] && [ "$DELETE_BRANCHES" = 1 ] && [ "$FILTERED" = 0 ]; then
    echo "--delete-branches with --execute deletes branches only for the worktrees or branches you name: add --branch NAME (repeatable) or --path GLOB" >&2
    exit 2
fi

# ---------------------------------------------------------------------------
# Locate the main checkout. The first entry of `git worktree list` is always
# the main worktree, whichever worktree we were invoked from.
# ---------------------------------------------------------------------------
git rev-parse --git-dir >/dev/null 2>&1 || { echo "not inside a git repository" >&2; exit 2; }
# (awk reads the whole listing: an early `exit` would SIGPIPE git under pipefail)
MAIN="$(git worktree list --porcelain | awk 'NR==1 && $1=="worktree" {sub(/^worktree /, ""); print}')"
[ -d "$MAIN" ] || { echo "cannot resolve the main checkout" >&2; exit 2; }

BASE_SOURCE="--base"
if [ -z "$BASE" ]; then
    INTEGRATION="$(git -C "$MAIN" config --get elspeth.integrationBranch || true)"
    if [ -n "$INTEGRATION" ] && git -C "$MAIN" show-ref --verify --quiet "refs/heads/$INTEGRATION"; then
        BASE="refs/heads/$INTEGRATION"; BASE_SOURCE="git config elspeth.integrationBranch"
    elif [ -n "$INTEGRATION" ]; then
        echo "git config elspeth.integrationBranch names '$INTEGRATION', which is not a local branch; pass --base" >&2
        exit 2
    fi
fi
if [ -z "$BASE" ]; then
    BASE_SOURCE="main checkout's branch"
    BASE="$(git -C "$MAIN" branch --show-current)"
    # Fully qualify the derived default: rev-parse prefers a TAG over a branch of
    # the same name, so a stray tag would silently redefine "landed".
    [ -n "$BASE" ] && BASE="refs/heads/$BASE"
    if [ -z "$BASE" ]; then
        echo "main checkout is detached; pass --base REF to define \"landed\"" >&2
        exit 2
    fi
fi
BASE_SHA="$(git -C "$MAIN" rev-parse --verify --quiet "${BASE}^{commit}")" \
    || { echo "--base $BASE does not resolve to a commit" >&2; exit 2; }

# Pushed history is the record of "landed". When the base is a local branch and
# origin's copy of it exists but lags behind (unpushed merges, which a later
# reset of the line can drop), "landed" also requires ancestry of origin's copy.
case "$BASE" in
    refs/heads/*) base_branch="${BASE#refs/heads/}" ;;
    refs/*)       base_branch="" ;;
    *)            base_branch="$BASE" ;;
esac
PUSHED_SHA=""; UNPUSHED=0
if [ -n "$base_branch" ] \
    && [ "$(git -C "$MAIN" rev-parse --verify --quiet "refs/heads/$base_branch^{commit}" || true)" = "$BASE_SHA" ] \
    && origin_sha="$(git -C "$MAIN" rev-parse --verify --quiet "refs/remotes/origin/$base_branch^{commit}")"; then
    UNPUSHED="$(git -C "$MAIN" rev-list --count "$origin_sha..$BASE_SHA")" \
        || { echo "cannot count the base's commits not on origin/$base_branch" >&2; exit 3; }
    [ "$UNPUSHED" -gt 0 ] && PUSHED_SHA="$origin_sha"
fi

is_protected() { case "$1" in main|master|release/*|integration/*) return 0 ;; *) return 1 ;; esac; }

for b in "${!BRANCH_FILTER[@]}"; do
    git -C "$MAIN" show-ref --verify --quiet "refs/heads/$b" \
        || { echo "--branch $b: no local branch $b" >&2; exit 2; }
done

# ---------------------------------------------------------------------------
# Superseded verdicts: strict input. Every line is branch<TAB>verified-by<TAB>
# evidence, or a detached worktree's full HEAD in place of the branch; anything
# else refuses before a single worktree is acted on.
# ---------------------------------------------------------------------------
declare -A SUPERSEDED=() SUPERSEDED_HEAD=()
if [ -n "$SUPERSEDED_FILE" ]; then
    [ -f "$SUPERSEDED_FILE" ] || { echo "--superseded $SUPERSEDED_FILE: no such file" >&2; exit 2; }
    lineno=0
    while IFS= read -r line || [ -n "$line" ]; do
        lineno=$((lineno + 1))
        [[ -z "${line//[[:space:]]/}" || "$line" == \#* ]] && continue
        IFS=$'\t' read -r sb sv se sx <<<"$line"
        if [ -z "$sb" ] || [ -z "$sv" ] || [ -z "$se" ] || [ -n "$sx" ]; then
            echo "--superseded $SUPERSEDED_FILE:$lineno: need exactly branch<TAB>verified-by<TAB>evidence" >&2; exit 2
        fi
        if [[ "$sb" =~ ^([0-9a-f]{40}|[0-9a-f]{64})$ ]]; then
            [ -z "${SUPERSEDED_HEAD[$sb]:-}" ] || { echo "--superseded $SUPERSEDED_FILE:$lineno: $sb listed twice" >&2; exit 2; }
            SUPERSEDED_HEAD["$sb"]="verified-by $sv; evidence $se; HEAD was $sb"
            continue
        fi
        if is_protected "$sb"; then
            echo "--superseded $SUPERSEDED_FILE:$lineno: $sb is a protected branch and is never deleted" >&2; exit 2
        fi
        git -C "$MAIN" show-ref --verify --quiet "refs/heads/$sb" \
            || { echo "--superseded $SUPERSEDED_FILE:$lineno: no local branch $sb" >&2; exit 2; }
        [ -z "${SUPERSEDED[$sb]:-}" ] || { echo "--superseded $SUPERSEDED_FILE:$lineno: $sb listed twice" >&2; exit 2; }
        SUPERSEDED["$sb"]="verified-by $sv; evidence $se"
    done <"$SUPERSEDED_FILE"
fi

# A failed history read must never turn the first-parent set into an empty set.
if ! first_parent="$(git -C "$MAIN" rev-list --first-parent "$BASE_SHA")" || [ -z "$first_parent" ]; then
    echo "cannot read the first-parent chain for --base $BASE" >&2
    exit 3
fi
declare -A FIRST_PARENT=()
while IFS= read -r tip; do FIRST_PARENT["$tip"]=1; done <<<"$first_parent"

landed() {
    # The second argument is the full branch ref, or empty for a detached HEAD.
    local tip="$1" branch_ref="$2"
    [ -n "$tip" ] && { [ -z "$branch_ref" ] || [ -z "${FIRST_PARENT[$tip]:-}" ]; } \
        && git -C "$MAIN" merge-base --is-ancestor "$tip" "$BASE_SHA" \
        && { [ -z "$PUSHED_SHA" ] || git -C "$MAIN" merge-base --is-ancestor "$tip" "$PUSHED_SHA"; }
}
# Commits a not-landed tip holds beyond the record of "landed" (origin's copy
# when the base is ahead of it).
AHEAD_SHA="${PUSHED_SHA:-$BASE_SHA}"

# ---------------------------------------------------------------------------
# Snapshot the paths of every live process ONCE. A worktree is IN-USE when some
# process's cwd, command line or PYTHONPATH names the worktree or a path beneath
# it. Processes we cannot inspect are simply not counted.
# ---------------------------------------------------------------------------
# An argument can hold a path beside other text (--opt=PATH, a sh -c command).
PATH_BREAKS=$'[][:space:]:=;&|()<>,"\'`[]'
snapshot_paths() {
    # The process list comes first: a child forked below shows our own command line.
    local -a procs=(/proc/[0-9]*) words=()
    local -A own=()
    local pid=$$ d entry
    while [ "${pid:-0}" -gt 1 ]; do
        own["$pid"]=1
        pid="$(awk '/^PPid:/ {print $2}' "/proc/$pid/status" 2>/dev/null || true)"
    done
    PATHS="$(
        for d in "${procs[@]}"; do
            readlink "$d/cwd" 2>/dev/null || true
            [ -z "${own[${d#/proc/}]:-}" ] || continue
            words=()
            { mapfile -d '' -t words <"$d/cmdline"; } 2>/dev/null || true
            while IFS= read -r -d '' entry; do
                case "$entry" in PYTHONPATH=*) words+=("${entry#PYTHONPATH=}") ;; esac
            done 2>/dev/null <"$d/environ" || true
            [ ${#words[@]} -eq 0 ] || printf '%s\n' "${words[@]}" "${words[@]//$PATH_BREAKS/$'\n'}"
        done | sort -u
    )"
}
snapshot_paths

in_use() {
    local wt="$1"
    # exact match or prefix match with a path separator
    grep -qxF -- "$wt" <<<"$PATHS" || grep -qF -- "$wt/" <<<"$PATHS"
}

# ---------------------------------------------------------------------------
# Parse the porcelain listing into one classified row per worktree.
# Porcelain blocks look like:
#   worktree /abs/path
#   HEAD <sha>
#   branch refs/heads/name        (or: detached)
#   locked [reason]               (optional)
#   prunable [reason]             (optional)
#   <blank line>
# ---------------------------------------------------------------------------
declare -a ROWS=()          # "CLASS|AHEAD|VENV|BRANCH|PATH"
declare -a MISSING=() REMOVABLE=() NOVENV=() PRESENT=()
declare -A BRANCH_OF=() IGNORED_OF=() SUPERSEDED_WT=() CHECKED_OUT=() ROW_BRANCH=() DETACHED_HEAD=() HEAD_OF=()

PATH_MATCHED=0
wt="" head="" branch="" locked=0 prunable=0
reset() { wt="" head="" branch="" locked=0 prunable=0; }
flush() {
    [ -n "$wt" ] || return 0
    local class="" ahead="-" venv="-" verdict="" shortbranch="${branch#refs/heads/}"
    [ -n "$shortbranch" ] || shortbranch="(detached)"
    # Recorded for EVERY worktree, before any filter: "this branch has no
    # worktree" must be proved against the whole listing, not the filtered part.
    if [ -n "$branch" ]; then
        CHECKED_OUT["$shortbranch"]=1; verdict="${SUPERSEDED[$shortbranch]:-}"
    elif [ -n "$head" ] && [ "$wt" != "$MAIN" ]; then
        DETACHED_HEAD["$head"]=1; verdict="${SUPERSEDED_HEAD[$head]:-}"
    fi
    if [ -n "$PATH_GLOB" ]; then
        # shellcheck disable=SC2053  # the glob is meant to be unquoted here
        # Reset ALL parsed state on a filtered-out block: leaving `prunable`
        # behind once mis-classified the next matching worktree as MISSING.
        [[ "$wt" == $PATH_GLOB ]] || { reset; return 0; }
        PATH_MATCHED=$((PATH_MATCHED + 1))   # counted before --branch narrows it further
    fi
    if [ ${#BRANCH_FILTER[@]} -gt 0 ] && { [ -z "$branch" ] || [ -z "${BRANCH_FILTER[$shortbranch]:-}" ]; }; then
        reset; return 0
    fi
    [ -z "$branch" ] || ROW_BRANCH["$shortbranch"]=1

    if [ "$wt" = "$MAIN" ]; then
        class="MAIN"
    elif [ "$prunable" = 1 ] || [ ! -d "$wt" ]; then
        class="MISSING"; MISSING+=("$wt")
    else
        # present worktree: venv status is independent of the class
        if [ -e "$wt/.venv" ]; then venv="ok"; else venv="NO-VENV"; NOVENV+=("$wt"); fi
        PRESENT+=("$wt")
        if [ "$locked" = 1 ]; then
            class="LOCKED"
        elif in_use "$wt"; then
            class="IN-USE"
        else
            # One status call answers both "dirty?" and "ignored content?".
            # --no-optional-locks: do not rewrite the worktree's index on a read.
            # The `if` form is deliberate: under `set -e` a failing command
            # substitution in a plain assignment would abort the whole script,
            # and swallowing it would read as "clean" (the fail-open the reviewer
            # reached by breaking a .git pointer).
            local st="" st_ok=1
            if st="$(git --no-optional-locks -C "$wt" status --porcelain --ignored=matching 2>/dev/null)"; then :; else st_ok=0; fi
            local dirty ignored
            dirty="$(grep -v '^!!' <<<"$st" || true)"
            ignored="$(grep '^!! ' <<<"$st" | sed 's/^!! //' \
                | grep -vE '^(\.venv/?|\.coverage|.*/?(__pycache__|\.pytest_cache|\.mypy_cache|\.ruff_cache|\.hypothesis|\.benchmarks|[^/]*\.egg-info)/?)$' \
                | grep -vE '(^|/)__pycache__/|\.pyc$' || true)"
            # An EMPTY regular .env at the root is a test runner's stop-file for
            # pytest-dotenv's upward search, not content. Any byte in it, or a
            # symlink, keeps it counted.
            if [ -f "$wt/.env" ] && [ ! -L "$wt/.env" ] && [ ! -s "$wt/.env" ]; then
                ignored="$(grep -vx '\.env' <<<"$ignored" || true)"
            fi
            # A SYMLINKED frontend node_modules (--link-node-modules) is a link to
            # the main checkout's deps, like the .venv link: removing the worktree
            # unlinks it and leaves its target alone. A real directory stays counted.
            if [ -L "$wt/$FRONTEND/node_modules" ]; then
                ignored="$(grep -vx "$FRONTEND/node_modules" <<<"$ignored" || true)"
            fi
            if [ -n "$ignored" ]; then
                local entry entry_path first_content
                ignored="$(
                    while IFS= read -r entry; do
                        entry_path="$wt/${entry%/}"
                        # Strip the trailing slash before testing for symlinks.
                        # A failed traversal cannot establish that a directory is empty.
                        if [[ "$entry" == */ ]] && [ -d "$entry_path" ] && [ ! -L "$entry_path" ] \
                            && first_content="$(find "$entry_path" -mindepth 1 ! -type d -print -quit 2>/dev/null)" \
                            && [ -z "$first_content" ]; then
                            continue
                        fi
                        printf '%s\n' "$entry"
                    done <<<"$ignored"
                )"
            fi
            if [ "$st_ok" = 0 ]; then
                class="UNKNOWN"
            elif [ -n "$dirty" ]; then
                class="DIRTY"
            elif is_protected "$shortbranch"; then
                class="PROTECTED"
            elif ! landed "$head" "$branch" && [ -z "$verdict" ]; then
                if [ -n "$branch" ] && [ -n "${FIRST_PARENT[$head]:-}" ]; then
                    class="FRESH"; ahead=0
                else
                    class="UNMERGED"
                    ahead="$(git -C "$MAIN" rev-list --count "$AHEAD_SHA..$head")"
                fi
            elif [ -n "$ignored" ] && [ "$DISCARD_IGNORED" = 0 ]; then
                class="IGNORED"
                IGNORED_OF["$wt"]="$(grep -c . <<<"$ignored") item(s): $(head -n 3 <<<"$ignored" | tr '\n' ' ')"
            elif ! landed "$head" "$branch"; then
                # Reached only with a verdict (see FRESH and UNMERGED above).
                class="SUPERSEDED"; REMOVABLE+=("$wt"); BRANCH_OF["$wt"]="${branch#refs/heads/}"; SUPERSEDED_WT["$wt"]="$verdict"
                ahead="$(git -C "$MAIN" rev-list --count "$AHEAD_SHA..$head")"
            else
                class="REMOVABLE"; REMOVABLE+=("$wt"); BRANCH_OF["$wt"]="${branch#refs/heads/}"
            fi
            HEAD_OF["$wt"]="$head"
        fi
    fi
    ROWS+=("$class|$ahead|$venv|$shortbranch|$wt")
    reset
}

if ! worktrees="$(git -C "$MAIN" worktree list --porcelain)" || [ -z "$worktrees" ]; then
    echo "cannot read registered worktrees" >&2
    exit 3
fi
while IFS= read -r line; do
    case "$line" in
        "worktree "*) flush; wt="${line#worktree }" ;;
        "HEAD "*)     head="${line#HEAD }" ;;
        "branch "*)   branch="${line#branch }" ;;
        detached)     branch="" ;;
        locked*)      locked=1 ;;
        prunable*)    prunable=1 ;;
        "")           flush ;;
    esac
done <<<"$worktrees"
flush
for sha in "${!SUPERSEDED_HEAD[@]}"; do
    [ -n "${DETACHED_HEAD[$sha]:-}" ] \
        || { echo "--superseded $SUPERSEDED_FILE: no detached worktree is at $sha" >&2; exit 2; }
done

# Keep the sorted ref list for reporting and deletion, with a map for validation.
if ! local_refs="$(git -C "$MAIN" for-each-ref --sort=refname --format='%(refname:lstrip=2) %(objectname)' refs/heads)"; then
    echo "cannot read local branch refs" >&2
    exit 3
fi
declare -a LANDED_REFS=()
declare -A LANDED_TIP=()
while read -r b tip; do
    [ -n "$b" ] || continue
    [ -z "${CHECKED_OUT[$b]:-}" ] && [ -z "${SUPERSEDED[$b]:-}" ] || continue
    is_protected "$b" && continue
    landed "$tip" "refs/heads/$b" || continue
    LANDED_REFS+=("$b")
    LANDED_TIP["$b"]="$tip"
done <<<"$local_refs"

# ---------------------------------------------------------------------------
# A filter that matches nothing refuses here, before the report and before any
# action: an empty filtered run is indistinguishable from "nothing to do".
# ---------------------------------------------------------------------------
if [ -n "$PATH_GLOB" ] && [ "$PATH_MATCHED" -eq 0 ]; then
    echo "--path '$PATH_GLOB' matches no registered worktree (globs are matched against absolute paths)" >&2
    exit 2
fi
for b in "${!BRANCH_FILTER[@]}"; do
    [ -n "${ROW_BRANCH[$b]:-}" ] && continue
    if { [ -n "${SUPERSEDED[$b]:-}" ] || [ -n "${LANDED_TIP[$b]:-}" ]; } \
        && [ -z "${CHECKED_OUT[$b]:-}" ] && [ -z "$PATH_GLOB" ]; then continue; fi
    if [ -n "${CHECKED_OUT[$b]:-}" ]; then
        echo "--branch $b: its worktree is outside --path '$PATH_GLOB'; nothing would act on it" >&2
    elif [ -n "${SUPERSEDED[$b]:-}" ]; then
        echo "--branch $b: a --superseded branch with no worktree, which --path cannot name; drop --path" >&2
    elif [ -n "${LANDED_TIP[$b]:-}" ]; then
        echo "--branch $b: a LANDED-REF with no worktree, which --path cannot name; drop --path" >&2
    else
        echo "--branch $b: no worktree has it checked out and it is neither a LANDED-REF nor a --superseded branch; nothing would act on it" >&2
    fi
    exit 2
done

# ---------------------------------------------------------------------------
# Report
# ---------------------------------------------------------------------------
echo "main checkout : $MAIN"
echo "base (landed) : $BASE @ ${BASE_SHA:0:9}   (from $BASE_SOURCE)"
if [ -n "$PUSHED_SHA" ]; then
    echo "base (pushed) : origin/$base_branch @ ${PUSHED_SHA:0:9}   ($BASE is $UNPUSHED commit(s) ahead of it: \"landed\" means an ancestor of both)"
fi
if [ "$BASE_SOURCE" = "main checkout's branch" ]; then
    # Two plain writes, not `tee /dev/stderr`: reopening stderr by path rewinds a
    # log file that already holds stdout (`> log 2>&1`) and overwrites its head.
    warning="the base was not chosen (no --base, no git config elspeth.integrationBranch): \"landed\" means landed on $BASE, the main checkout's branch, not on the integration line"
    echo "WARNING       : $warning"
    echo "WARNING: $warning" >&2
fi
if [ "$FILTERED" = 1 ]; then
    echo "filter        :$([ -n "$PATH_GLOB" ] && printf ' --path %s' "$PATH_GLOB")$(for b in "${!BRANCH_FILTER[@]}"; do printf ' --branch %s' "$b"; done | sort -u)   (every action is limited to it)"
fi
[ -n "$SUPERSEDED_FILE" ] && echo "superseded    : $((${#SUPERSEDED[@]} + ${#SUPERSEDED_HEAD[@]})) verdict(s) from $SUPERSEDED_FILE"
echo "mode          : $([ "$EXECUTE" = 1 ] && echo EXECUTE || echo DRY-RUN)$([ "$LINK_VENV" = 1 ] && echo ' (link-venv only: nothing is removed)')$([ "$LINK_NODE" = 1 ] && echo ' (link-node-modules only: nothing is removed)')"
echo

if [ "$QUIET" = 0 ]; then
    printf '%-10s %6s %-8s %-48s %s\n' CLASS AHEAD VENV BRANCH PATH
    for row in "${ROWS[@]}"; do
        IFS='|' read -r c a v b p <<<"$row"
        printf '%-10s %6s %-8s %-48s %s\n' "$c" "$a" "$v" "$b" "$p"
        [ "$c" = IGNORED ] && printf '%-10s %6s %-8s %-48s   holds %s\n' '' '' '' '' "${IGNORED_OF[$p]}"
    done
    echo
    if [ ${#LANDED_REFS[@]} -gt 0 ]; then
        for b in "${LANDED_REFS[@]}"; do
            tip="${LANDED_TIP[$b]}"
            printf 'LANDED-REF %s %.9s   # merged into %s; no worktree\n' "$b" "$tip" "$BASE"
        done
        echo
    fi
fi

count() { local k="$1" n=0; for row in "${ROWS[@]}"; do [ "${row%%|*}" = "$k" ] && n=$((n+1)); done; echo "$n"; }
echo "summary: main=$(count MAIN) missing=$(count MISSING) locked=$(count LOCKED) in-use=$(count IN-USE)" \
     "dirty=$(count DIRTY) unknown=$(count UNKNOWN) protected=$(count PROTECTED) unmerged=$(count UNMERGED) ignored=$(count IGNORED)" \
     "fresh=$(count FRESH) superseded=$(count SUPERSEDED) removable=$(count REMOVABLE) no-venv=${#NOVENV[@]}"
echo

# ---------------------------------------------------------------------------
# Actions. Every action is printed in the form that would run; under DRY-RUN
# that is all that happens.
# ---------------------------------------------------------------------------
FAILED=0
act() {
    # act <description> <command...>
    local desc="$1"; shift
    if [ "$EXECUTE" = 1 ]; then
        echo "RUN   $desc"
        if "$@"; then echo "  ok"; else echo "  FAILED (exit $?)"; FAILED=1; fi
    else
        echo "WOULD $desc"
    fi
}

if [ "$LINK_VENV" = 1 ] || [ "$LINK_NODE" = 1 ]; then
    # Repair-only modes: create missing links and stop before cleanup actions.
    declare -a NODE_LINK=() NODE_REFUSED=()
    if [ "$LINK_NODE" = 1 ]; then
        # Decided in full BEFORE any action, so a refusal changes nothing.
        NM_SRC="$MAIN/$FRONTEND/node_modules"
        MAIN_LOCK="$MAIN/$FRONTEND/package-lock.json"
        if [ ! -d "$NM_SRC" ] || [ -L "$NM_SRC" ] || [ ! -f "$MAIN_LOCK" ]; then
            echo "--link-node-modules: the main checkout has no $FRONTEND/node_modules directory or no package-lock.json beside it; install the deps there first" >&2
            exit 2
        fi
        for w in "${PRESENT[@]}"; do
            [ -f "$w/$FRONTEND/package.json" ] || continue      # no frontend in this tree
            nm="$w/$FRONTEND/node_modules"
            if [ -L "$nm" ] && [ -d "$nm" ]; then               # an existing, working link
                cmp -s "$w/$FRONTEND/package-lock.json" "$MAIN_LOCK" \
                    || NODE_REFUSED+=("$w: already linked, but its package-lock.json differs from the main checkout's")
                continue
            fi
            if [ -e "$nm" ] && [ ! -L "$nm" ]; then continue; fi  # a real directory: never touched
            if cmp -s "$w/$FRONTEND/package-lock.json" "$MAIN_LOCK"; then NODE_LINK+=("$w")
            else NODE_REFUSED+=("$w: its package-lock.json is missing or differs from the main checkout's"); fi
        done
        if [ ${#NODE_REFUSED[@]} -gt 0 ]; then
            for r in "${NODE_REFUSED[@]}"; do echo "refused: $r" >&2; done
            echo "--link-node-modules links only where package-lock.json is byte-identical to the main checkout's; nothing was done. Narrow the run with --path/--branch, or install that worktree's own deps" >&2
            exit 2
        fi
    fi
    [ "$LINK_VENV" = 1 ] && for w in "${NOVENV[@]}"; do
        # A dangling symlink (target moved) is replaced; a real directory is left alone,
        # because a worktree with its own venv is a deliberate choice, not a defect.
        if [ -L "$w/.venv" ]; then act "rm dangling $w/.venv" rm -f "$w/.venv"; fi
        [ -d "$w/.venv" ] && continue
        act "ln -s $MAIN/.venv $w/.venv" ln -s "$MAIN/.venv" "$w/.venv"
    done
    for w in "${NODE_LINK[@]}"; do
        nm="$w/$FRONTEND/node_modules"
        if [ -L "$nm" ]; then act "rm dangling $nm" rm -f "$nm"; fi   # only a link reaches here
        act "ln -s $NM_SRC $nm" ln -s "$NM_SRC" "$nm"
    done
    if [ "$EXECUTE" = 0 ] && { { [ "$LINK_VENV" = 1 ] && [ ${#NOVENV[@]} -gt 0 ]; } || [ ${#NODE_LINK[@]} -gt 0 ]; }; then
        echo
        echo "dry-run: re-run with --execute to apply the actions above"
    fi
    exit "$FAILED"
fi

remove_missing() {
    # Re-check at action time: the directory must still be absent. --force is
    # what git requires to drop a registration whose directory is gone; with
    # nothing on disk there is nothing it can destroy.
    [ ! -e "$1" ] || { echo "  refusing: $1 exists now"; return 1; }
    git -C "$MAIN" worktree remove --force "$1"
}
if [ ${#MISSING[@]} -gt 0 ]; then
    if [ "$FILTERED" = 1 ]; then
        # Bounded to the filter (--path or --branch): a repo-wide prune would also
        # drop every OTHER lane's missing registration and the count would be wrong.
        for w in "${MISSING[@]}"; do act "git worktree remove --force $w   # MISSING: directory absent" remove_missing "$w"; done
    else
        # `git worktree prune` drops every registration whose directory is gone.
        # Idempotent; harmless when there is nothing to prune.
        act "git worktree prune -v   # ${#MISSING[@]} MISSING registration(s)" git -C "$MAIN" worktree prune -v
    fi
fi

for w in "${REMOVABLE[@]}"; do
    # Re-take the IN-USE snapshot for this path at action time: the classification
    # pass is seconds old and a process may have entered the tree since (TOCTOU).
    if [ "$EXECUTE" = 1 ]; then
        snapshot_paths
        if in_use "$w"; then echo "SKIP  git worktree remove $w   # became IN-USE since classification"; continue; fi
        # No branch keeps a commit made in a detached worktree since then.
        if [ -z "${BRANCH_OF[$w]}" ] && [ "$(git -C "$w" rev-parse --verify --quiet HEAD || true)" != "${HEAD_OF[$w]}" ]; then
            echo "SKIP  git worktree remove $w   # its HEAD changed since classification"; continue
        fi
    fi
    # No --force: git re-checks cleanliness itself, a second guard behind ours.
    why="landed in $BASE"; [ -n "${SUPERSEDED_WT[$w]:-}" ] && why="superseded: ${SUPERSEDED_WT[$w]}"
    act "git worktree remove $w   # $why" git -C "$MAIN" worktree remove "$w"
    [ "$DELETE_BRANCHES" = 1 ] && [ "$FILTERED" = 1 ] || continue
    if is_protected "${BRANCH_OF[$w]}"; then
        # A protected integration branch is never deleted, landed or not: a
        # worktree that happens to have it checked out says nothing about it.
        echo "SKIP  git branch -D ${BRANCH_OF[$w]}   # protected integration branch"
    elif [ -n "${BRANCH_OF[$w]}" ]; then
        # -D rather than -d: -d only accepts branches merged into HEAD/upstream,
        # but we already checked the merge landing on --base or a recorded verdict.
        # Skipped under DRY-RUN like everything else.
        act "git branch -D ${BRANCH_OF[$w]}   # $why" git -C "$MAIN" branch -D "${BRANCH_OF[$w]}"
    fi
done

if [ "$DELETE_BRANCHES" = 1 ] && [ "$FILTERED" = 0 ]; then
    echo "NOTE  branch deletion needs --branch or --path; add one to see and run it"
    if [ ${#MISSING[@]} -gt 0 ] || [ ${#REMOVABLE[@]} -gt 0 ]; then
        echo
        echo "dry-run: omit --delete-branches and re-run with --execute to apply the worktree actions above"
    fi
    exit "$FAILED"
fi

# Listed branches with no worktree at all: only the branch remains to delete.
# CHECKED_OUT covers every worktree (it is recorded before filtering). A path
# filter cannot name a branch with no worktree, so under --path these are
# skipped; under --branch only the named ones act.
for b in "${!SUPERSEDED[@]}"; do
    [ -z "${CHECKED_OUT[$b]:-}" ] || continue
    if [ -n "$PATH_GLOB" ]; then
        echo "SKIP  git branch -D $b   # superseded, but --path filters worktrees; use --branch $b instead"
    elif [ ${#BRANCH_FILTER[@]} -gt 0 ] && [ -z "${BRANCH_FILTER[$b]:-}" ]; then
        echo "SKIP  git branch -D $b   # superseded, but not named by --branch"
    elif [ "$DELETE_BRANCHES" = 1 ]; then
        act "git branch -D $b   # superseded (no worktree): ${SUPERSEDED[$b]}" git -C "$MAIN" branch -D "$b"
    elif [ "$FILTERED" = 0 ]; then
        echo "NOTE  $b is superseded and has no worktree; add --delete-branches --branch $b to delete it"
    else
        echo "NOTE  $b is superseded and has no worktree; add --delete-branches to delete it"
    fi
done

for b in "${LANDED_REFS[@]}"; do
    if [ -n "$PATH_GLOB" ]; then
        echo "SKIP  git branch -D $b   # landed, but --path filters worktrees; use --branch $b instead"
    elif [ ${#BRANCH_FILTER[@]} -gt 0 ] && [ -z "${BRANCH_FILTER[$b]:-}" ]; then
        echo "SKIP  git branch -D $b   # landed, but not named by --branch"
    elif [ "$DELETE_BRANCHES" = 1 ] && [ -n "${BRANCH_FILTER[$b]:-}" ]; then
        # A ref may have moved since classification. Git guards against deletion
        # of a branch that is now checked out in a worktree.
        if [ "$EXECUTE" = 1 ] && [ "$(git -C "$MAIN" show-ref --verify --hash "refs/heads/$b" 2>/dev/null)" != "${LANDED_TIP[$b]}" ]; then
            echo "SKIP  git branch -D $b   # ref changed since classification"
            continue
        fi
        act "git branch -D $b   # merged into $BASE; no worktree" git -C "$MAIN" branch -D -- "$b"
    fi
done

if [ "$EXECUTE" = 0 ] && { [ ${#MISSING[@]} -gt 0 ] || [ ${#REMOVABLE[@]} -gt 0 ]; }; then
    echo
    echo "dry-run: re-run with --execute to apply the actions above"
fi

exit "$FAILED"
