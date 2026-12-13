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
#        IN-USE     a live process has its cwd inside it       keep
#        DIRTY      uncommitted or untracked files             keep (never discard work)
#        UNKNOWN    `git status` itself failed there           keep (cannot prove clean)
#        PROTECTED  its branch is main, master, release/* or   keep, always: no flag
#                   integration/* (a line's worktree)          (--discard-ignored,
#                                                              --branch) removes it
#        UNMERGED   commits not reachable from --base          keep (work not landed)
#        SUPERSEDED UNMERGED, but its branch is listed in the     -> remove
#                   --superseded file: a recorded human verdict
#                   that integration does the same or better
#        IGNORED    clean and landed, but holds gitignored     keep unless
#                   content beyond caches (.claude/lanes/,     --discard-ignored
#                   .elspeth/, data/, a non-empty .env ...)
#        REMOVABLE  clean, landed, no such content             -> remove
#   3. Flags NO-VENV on present worktrees that lack the `.venv` symlink back to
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
#     names neither a worktree's branch nor a --superseded branch without a
#     worktree refuses, all before any action runs.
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
#   - "landed" means `git merge-base --is-ancestor <head> <base>`, not a branch
#     name match. A squash-merged or reimplemented branch therefore shows
#     UNMERGED — correct, because its commits are not in the base. Patch
#     equivalence cannot prove such a branch superseded; only a recorded verdict
#     can. Write it into a --superseded file (one line per branch:
#     `branch<TAB>verified-by<TAB>evidence`), and the tool removes the clean
#     worktree and, with --delete-branches, deletes the branch, echoing the
#     evidence line. Every other protection still applies first: a listed branch
#     whose tree is DIRTY, IN-USE, LOCKED, UNKNOWN or IGNORED is kept.
#   - protected branches (main, master, release/*, integration/*) are never
#     deleted, landed, listed or not, and a worktree that has one checked out is
#     never removed: it classifies PROTECTED ahead of the landed and ignored
#     tests, so neither --discard-ignored nor --branch can make it REMOVABLE.
#   - IN-USE is decided from /proc/<pid>/cwd, never from a pgrep pattern:
#     every session invokes the same .venv python, so a pattern matches siblings.
#   - --delete-branches only acts on the branch of a worktree that was
#     REMOVABLE (landed) or SUPERSEDED (listed), and on listed branches that have
#     no worktree; it never deletes an unlanded branch nobody recorded a verdict for.
#   - executing with --delete-branches requires --branch or --path. An unfiltered
#     dry run previews worktree actions and reports that branch deletion needs a filter.
#   - --branch NAME (repeatable) limits EVERY action, worktree and branch alike,
#     to the named branches: an unnamed REMOVABLE worktree, an unnamed MISSING
#     registration and an unnamed listed branch are all left alone. It is the
#     way to delete one branch-only SUPERSEDED entry without the run removing
#     every other REMOVABLE worktree. Under --path a listed branch with no
#     worktree is skipped (the path filter cannot name it); use --branch.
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
#                        line per branch (# comments and blank lines allowed); a
#                        malformed line, an unknown or protected branch refuses
#   --path GLOB          only consider worktrees whose absolute path matches GLOB
#                        (GLOB must start with / or *; a relative one is refused)
#   --branch NAME        only consider worktrees on branch NAME and, with
#                        --superseded, the listed branch NAME; repeatable; every
#                        NAME must be a local branch
#   --delete-branches    delete branches of removed REMOVABLE or SUPERSEDED
#                        worktrees and selected superseded branches with no
#                        worktree. Requires --branch or --path with --execute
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
#   --quiet              print only actions and the summary, not the full table
#   -h, --help
#
# Exit codes:
#   0  report printed (dry-run) or every requested action succeeded
#   1  at least one action failed (the rest were still attempted)
#   2  usage error or preconditions not met (including a filter that matches nothing,
#      and a --link-node-modules lock mismatch)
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

is_protected() { case "$1" in main|master|release/*|integration/*) return 0 ;; *) return 1 ;; esac; }

for b in "${!BRANCH_FILTER[@]}"; do
    git -C "$MAIN" show-ref --verify --quiet "refs/heads/$b" \
        || { echo "--branch $b: no local branch $b" >&2; exit 2; }
done

# ---------------------------------------------------------------------------
# Superseded verdicts: strict input. Every line is branch<TAB>verified-by<TAB>
# evidence; anything else refuses before a single worktree is classified.
# ---------------------------------------------------------------------------
declare -A SUPERSEDED=()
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
        if is_protected "$sb"; then
            echo "--superseded $SUPERSEDED_FILE:$lineno: $sb is a protected branch and is never deleted" >&2; exit 2
        fi
        git -C "$MAIN" show-ref --verify --quiet "refs/heads/$sb" \
            || { echo "--superseded $SUPERSEDED_FILE:$lineno: no local branch $sb" >&2; exit 2; }
        [ -z "${SUPERSEDED[$sb]:-}" ] || { echo "--superseded $SUPERSEDED_FILE:$lineno: $sb listed twice" >&2; exit 2; }
        SUPERSEDED["$sb"]="verified-by $sv; evidence $se"
    done <"$SUPERSEDED_FILE"
fi

# ---------------------------------------------------------------------------
# Snapshot the cwd of every live process ONCE. A worktree is IN-USE when some
# process's cwd is the worktree or lies beneath it. readlink fails on processes
# we cannot inspect; those are simply not counted.
# ---------------------------------------------------------------------------
CWDS="$(for d in /proc/[0-9]*; do readlink "$d/cwd" 2>/dev/null || true; done | sort -u)"

in_use() {
    local wt="$1"
    # exact match or prefix match with a path separator
    grep -qxF -- "$wt" <<<"$CWDS" || grep -qF -- "$wt/" <<<"$CWDS"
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
declare -A BRANCH_OF=() IGNORED_OF=() SUPERSEDED_WT=() CHECKED_OUT=()

PATH_MATCHED=0
wt="" head="" branch="" locked=0 prunable=0
reset() { wt="" head="" branch="" locked=0 prunable=0; }
flush() {
    [ -n "$wt" ] || return 0
    local class="" ahead="-" venv="-" shortbranch="${branch#refs/heads/}"
    [ -n "$shortbranch" ] || shortbranch="(detached)"
    # Recorded for EVERY worktree, before any filter: "this branch has no
    # worktree" must be proved against the whole listing, not the filtered part.
    CHECKED_OUT["$shortbranch"]=1
    if [ -n "$PATH_GLOB" ]; then
        # shellcheck disable=SC2053  # the glob is meant to be unquoted here
        # Reset ALL parsed state on a filtered-out block: leaving `prunable`
        # behind once mis-classified the next matching worktree as MISSING.
        [[ "$wt" == $PATH_GLOB ]] || { reset; return 0; }
        PATH_MATCHED=$((PATH_MATCHED + 1))   # counted before --branch narrows it further
    fi
    if [ ${#BRANCH_FILTER[@]} -gt 0 ] && [ -z "${BRANCH_FILTER[$shortbranch]:-}" ]; then
        reset; return 0
    fi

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
                # A line's worktree (e.g. the integration branch's fast-forward
                # tree) is always landed in itself; landed must not mean removable.
                class="PROTECTED"
            elif ! git -C "$MAIN" merge-base --is-ancestor "$head" "$BASE_SHA" \
                 && { [ -z "${SUPERSEDED[$shortbranch]:-}" ] || is_protected "$shortbranch"; }; then
                class="UNMERGED"
                ahead="$(git -C "$MAIN" rev-list --count "$BASE_SHA..$head")"
            elif [ -n "$ignored" ] && [ "$DISCARD_IGNORED" = 0 ]; then
                class="IGNORED"
                IGNORED_OF["$wt"]="$(grep -c . <<<"$ignored") item(s): $(head -n 3 <<<"$ignored" | tr '\n' ' ')"
            elif ! git -C "$MAIN" merge-base --is-ancestor "$head" "$BASE_SHA"; then
                # Reached only for a listed, unprotected branch (see the UNMERGED arm).
                class="SUPERSEDED"; REMOVABLE+=("$wt"); BRANCH_OF["$wt"]="$shortbranch"; SUPERSEDED_WT["$wt"]=1
                ahead="$(git -C "$MAIN" rev-list --count "$BASE_SHA..$head")"
            else
                class="REMOVABLE"; REMOVABLE+=("$wt"); BRANCH_OF["$wt"]="$shortbranch"
            fi
        fi
    fi
    ROWS+=("$class|$ahead|$venv|$shortbranch|$wt")
    reset
}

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
done < <(git -C "$MAIN" worktree list --porcelain; echo)

# ---------------------------------------------------------------------------
# A filter that matches nothing refuses here, before the report and before any
# action: an empty filtered run is indistinguishable from "nothing to do".
# ---------------------------------------------------------------------------
if [ -n "$PATH_GLOB" ] && [ "$PATH_MATCHED" -eq 0 ]; then
    echo "--path '$PATH_GLOB' matches no registered worktree (globs are matched against absolute paths)" >&2
    exit 2
fi
declare -A ROW_BRANCH=()
for row in "${ROWS[@]}"; do IFS='|' read -r _c _a _v b _p <<<"$row"; ROW_BRANCH["$b"]=1; done
for b in "${!BRANCH_FILTER[@]}"; do
    [ -n "${ROW_BRANCH[$b]:-}" ] && continue
    if [ -n "${SUPERSEDED[$b]:-}" ] && [ -z "${CHECKED_OUT[$b]:-}" ] && [ -z "$PATH_GLOB" ]; then continue; fi
    if [ -n "${CHECKED_OUT[$b]:-}" ]; then
        echo "--branch $b: its worktree is outside --path '$PATH_GLOB'; nothing would act on it" >&2
    elif [ -n "${SUPERSEDED[$b]:-}" ]; then
        echo "--branch $b: a --superseded branch with no worktree, which --path cannot name; drop --path" >&2
    else
        echo "--branch $b: no worktree has it checked out and it is not a --superseded branch; nothing would act on it" >&2
    fi
    exit 2
done

# ---------------------------------------------------------------------------
# Report
# ---------------------------------------------------------------------------
echo "main checkout : $MAIN"
echo "base (landed) : $BASE @ ${BASE_SHA:0:9}   (from $BASE_SOURCE)"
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
[ -n "$SUPERSEDED_FILE" ] && echo "superseded    : ${#SUPERSEDED[@]} verdict(s) from $SUPERSEDED_FILE"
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
fi

count() { local k="$1" n=0; for row in "${ROWS[@]}"; do [ "${row%%|*}" = "$k" ] && n=$((n+1)); done; echo "$n"; }
echo "summary: main=$(count MAIN) missing=$(count MISSING) locked=$(count LOCKED) in-use=$(count IN-USE)" \
     "dirty=$(count DIRTY) unknown=$(count UNKNOWN) protected=$(count PROTECTED) unmerged=$(count UNMERGED) ignored=$(count IGNORED)" \
     "superseded=$(count SUPERSEDED) removable=$(count REMOVABLE) no-venv=${#NOVENV[@]}"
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
    # Repair-only modes: create missing links and stop. No prune, no worktree
    # removal, no branch deletion — a fresh lane tree at the base tip
    # classifies as REMOVABLE, and repairing its links must not delete it.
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
        CWDS="$(for d in /proc/[0-9]*; do readlink "$d/cwd" 2>/dev/null || true; done | sort -u)"
        if in_use "$w"; then echo "SKIP  git worktree remove $w   # became IN-USE since classification"; continue; fi
    fi
    # No --force: git re-checks cleanliness itself, a second guard behind ours.
    why="landed in $BASE"; [ -n "${SUPERSEDED_WT[$w]:-}" ] && why="superseded: ${SUPERSEDED[${BRANCH_OF[$w]}]}"
    act "git worktree remove $w   # $why" git -C "$MAIN" worktree remove "$w"
    [ "$DELETE_BRANCHES" = 1 ] && [ "$FILTERED" = 1 ] || continue
    if is_protected "${BRANCH_OF[$w]}"; then
        # A protected integration branch is never deleted, landed or not: a
        # worktree that happens to have it checked out says nothing about it.
        echo "SKIP  git branch -D ${BRANCH_OF[$w]}   # protected integration branch"
    elif [ "${BRANCH_OF[$w]}" != "(detached)" ]; then
        # -D rather than -d: -d only accepts branches merged into HEAD/upstream,
        # but we already proved this head is an ancestor of --base (or a verdict
        # was recorded for it), which is the stronger, explicitly named test.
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

if [ "$EXECUTE" = 0 ] && { [ ${#MISSING[@]} -gt 0 ] || [ ${#REMOVABLE[@]} -gt 0 ]; }; then
    echo
    echo "dry-run: re-run with --execute to apply the actions above"
fi

exit "$FAILED"
