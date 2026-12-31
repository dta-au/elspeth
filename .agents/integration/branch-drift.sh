#!/usr/bin/env bash
# branch-drift.sh: compare BRANCH-REGISTER.md with git, read-only, and write BRANCH-DRIFT.md beside the register.
# Never fetches, prunes, or writes refs or worktrees. Compares LOCAL branches and the worktrees on them with the
# register's §2 and §3 tables. Dirty detached worktrees are compared by name against §6 Known: lines, excluding the
# main checkout. Untracked files always count (--untracked-files=all).
# A dirty detached worktree with a shared name is reported.
# A removed (prunable) detached worktree is a G entry.
# Known limit: a locked detached worktree is not yet distinguished. Git never marks a locked worktree prunable, so one
# whose directory is removed makes the report incomplete (exit 3), and one inside the main checkout whose .git file is
# deleted is read as CLEAN (git status climbs to the main checkout). No locked worktrees exist as of 2026-12-14.
# "Landed" means an ancestor of the LOCAL line ref that is off its first-parent chain (merged in) or
# recorded LANDED. A branch on the chain is reported in I. A row marked LANDED is checked against plain ancestry (F).
# A PRE-REGISTERED row with no local branch and no recorded sha is not yet created: reported in I, not B.
#   branch-drift.sh --register FILE [--repo PATH] [--line REF]
#   --register  required: the BRANCH-REGISTER.md to compare; BRANCH-DRIFT.md is written beside it.
#   --repo      default: the main checkout (the first `git worktree list` entry) of the git repository that holds the
#               current directory. Outside a git repository: exit 2.
#   --line      default: `git config elspeth.integrationBranch` read in --repo. Unset: exit 2.
#   -h, --help  print the usage line to stdout and exit 0.
# Register shape read: the §2 and §3 tables. Their columns are found by HEADER NAME ("Branch", "sha", "Owner" and "State" in
# §2 / "Proposed disposition" in §3); a Branch cell may hold several comma-separated branches with their shas in the
# same order. "Is this branch named at all" is a whole-token search of the whole file (§4's prose list counts; a
# name may be followed by "." or ","). A name found only outside the §2/§3 tables registers a branch only when the
# branch is an ancestor of the line (it holds nothing unlanded); otherwise the branch is in A.
# A name starting with refs/ outside refs/heads/ is a full ref. Check existence (B) and its commit (C or M).
# Only local branches enter A and D.
# O reports one entry per row with an empty Owner, "-" or "—", except LANDED, DELETED, SUPERSEDED, BACKUP or PROTECTED.
# I lists unnamed origin branches by short name (excluding origin/HEAD). For refs outside heads, remotes and tags,
# including refs/stash, I counts commits on no branch, remote or tag and says whether the register names the full ref.
# Refs with zero such commits are grouped by namespace.
# In §6, Known: lines have the form `Known: <worktree-name> DETACHED`.
# The name follows the same rules as a branch name. DETACHED must end the line or be followed by a space or comma.
# Any `## ` heading ends the current section.
# W reads the first table under ## Worktrees in WORKTREE-REGISTER.md beside --register. Columns by name:
# Tree, Path, HEAD, Branch, Note. Skip EXPORT branches. Resolve paths from --repo or ~/ via HOME and compare
# real paths. Exclude the main checkout and prunable trees. Report linked trees without rows and rows without trees.
# DETACHED or (detached), ignoring case and trailing text, must agree with git. Only detached HEADs are compared
# by prefix, even when clean. For each detached tree count commits unreachable from branches, remotes and tags.
# Note must contain HOLDS N commit (plural allowed) for a positive count N. A positive HOLDS note at zero is stale.
# When a detached HEAD moves, also count the old commit's history by the same rule, also excluding every worktree's
# current HEAD (a tree that committed on still holds it). Report a positive count
# on the move entry, or "not found" if the recorded prefix cannot be resolved (including "-").
# EXIT 0 means no drift. 1 means drift (sections A-G, W or O have entries). 3 means the report is INCOMPLETE (section P).
#   P includes a missing worktree register, heading, table or required column, wrong cell count, duplicate resolved
#   path, HEAD other than 7-40 hex digits or "-", or unexpected git errors resolving or counting commits.
#   Causes include an unreadable row or table, a missing header column, an empty table, a missing register, a malformed
#   §6 Known: line, a missing §6 section, or a tool failure (bad --line or --repo).
#   A status failure on a present detached worktree is exit 3.
#   2 means a usage error, including a flag with a missing or empty value. Sections M and I never change the exit code.
set -u
REPO=
REGISTER=
LINE=
# A flag with no value, or an empty one, is a usage error (exit 2). The value is read as ${2-}, so a missing one is
# empty: under set -u a bare $2 (and a ${2:?}) aborts with status 1, which is the drift code.
need_value() {
  if [ -z "$2" ]; then
    echo "branch-drift.sh: $1 needs a non-empty value" >&2; exit 2
  fi
}
while [ $# -gt 0 ]; do
  case "$1" in
    --repo) need_value "$1" "${2-}"; REPO=$2; shift 2 ;;
    --register) need_value "$1" "${2-}"; REGISTER=$2; shift 2 ;;
    --line) need_value "$1" "${2-}"; LINE=$2; shift 2 ;;
    -h|--help)
      echo "usage: branch-drift.sh --register FILE [--repo PATH] [--line REF]"
      echo "flags, defaults and exit codes: the header comment of this file"; exit 0 ;;
    *) echo "usage: branch-drift.sh --register FILE [--repo PATH] [--line REF]" >&2; exit 2 ;;
  esac
done
if [ -z "$REGISTER" ]; then
  echo "branch-drift.sh: --register FILE is required (the BRANCH-REGISTER.md to compare)" >&2; exit 2
fi
if [ -z "$REPO" ]; then
  WTLIST=$(git worktree list --porcelain 2>/dev/null) || WTLIST=
  REPO=${WTLIST%%$'\n'*}; REPO=${REPO#worktree }
  case "$WTLIST" in
    "worktree "*) ;;
    *) echo "branch-drift.sh: not inside a git repository; run it from one or give --repo" >&2; exit 2 ;;
  esac
fi
if [ -z "$LINE" ]; then
  LINE=$(git -C "$REPO" config --get elspeth.integrationBranch 2>/dev/null) || LINE=
  if [ -z "$LINE" ]; then
    echo "branch-drift.sh: set --line or git config elspeth.integrationBranch" >&2; exit 2
  fi
fi
OUT=$(dirname "$REGISTER")/BRANCH-DRIFT.md
python3 -I - "$REPO" "$REGISTER" "$LINE" "$OUT" <<'PY'
import os, re, subprocess, sys, tempfile, time, traceback
from collections import Counter
repo, reg, line, out = sys.argv[1:5]
# --- vocabulary: the register header's states ---------------------------------------------------------------
ACTIVE = ("FLYING", "HOLDING", "APPROACH")        # an owner is on it: commits ahead of the line are expected
MOVE_OK = ("FLYING", "APPROACH")                  # may move without drift (section M); any other state moving is C
LANDED_OK = ("LANDED", "DELETED", "SUPERSEDED", "BACKUP", "PROTECTED")  # being an ancestor of the line is expected
ABSENT_OK = ("DELETED",)                          # the local ref is expected to be gone
PROTECTED = re.compile(r"^(main|master|release/.+|integration/.+)$")   # = worktree-cleanup.sh is_protected
STATE_COL = {2: "State", 3: "Proposed disposition"}
# -----------------------------------------------------------------------------------------------------------
hdr = [f"# BRANCH-DRIFT (generated by branch-drift.sh at {time.strftime('%F %H:%M')}; do not edit)", ""]
def write(body, code):
    d = os.path.dirname(out) or "."
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".drift-")
    with os.fdopen(fd, "w") as f: f.write("\n".join(hdr + body) + "\n")
    os.replace(tmp, out); print(f"wrote {out} (exit {code})"); sys.exit(code)
def git(*a):
    return subprocess.run(["git", "-C", repo, *a], capture_output=True, text=True, check=True).stdout
def read_worktrees(P):
    register = os.path.join(os.path.dirname(reg), "WORKTREE-REGISTER.md")
    if not os.path.isfile(register):
        P.append(f"WORKTREE-REGISTER.md is missing ({register})")
        return None
    with open(register) as f:
        lines = f.read().splitlines()
    found = False
    header = None
    rows = {}
    for i, raw in enumerate(lines, 1):
        if raw.startswith("## "):
            if found: break
            found = raw.rstrip() == "## Worktrees"
            continue
        if not found: continue
        if not raw.startswith("|"):
            if header is not None: break
            continue
        where = f"line {i} (WORKTREE-REGISTER.md)"
        cells = [cell.strip() for cell in raw.strip()[1:].removesuffix("|").split("|")]
        if header is None:
            header = cells
            missing = [c for c in ("Tree", "Path", "HEAD", "Branch", "Note") if c not in header]
            if missing:
                P.append(f"{where}: missing column(s) {', '.join(missing)}")
                return None
            continue
        if len(cells) != len(header):
            P.append(f"{where}: {len(cells)} cells under a {len(header)}-column header")
            continue
        if all(re.fullmatch(r":?-+:?", c) for c in cells): continue
        row = dict(zip(header, cells))
        if row["Branch"].startswith("EXPORT"): continue
        if not re.fullmatch(r"[0-9a-fA-F]{7,40}|-", row["HEAD"]):
            P.append(f"{where}: invalid HEAD {row['HEAD']!r}")
            return None
        path = os.path.realpath(os.path.join(repo, os.path.expanduser(row["Path"])))
        if path in rows:
            P.append(f"{where}: duplicate path {path} (also line {rows[path][0]})")
            continue
        rows[path] = (i, row)
    if header is None:
        P.append("WORKTREE-REGISTER.md: " + ("no table under ## Worktrees" if found else "missing ## Worktrees"))
        return None
    return rows

def unreferenced_count(sha, label, P, held=()):
    try:
        return int(git("rev-list", "--count", sha, "--not", "--branches", "--remotes", "--tags", *held))
    except subprocess.CalledProcessError as exc:
        detail = " ".join(exc.stderr.splitlines())
        P.append(f"{label}: git rev-list failed for {sha} (exit {exc.returncode}): {detail}")
        return None

def old_head_note(recorded, label, P, held):
    missing = f"; old HEAD {recorded} not found"
    if recorded == "-": return missing
    try:
        old = git("rev-parse", "--verify", "--quiet", recorded + "^{commit}").strip()
    except subprocess.CalledProcessError as exc:
        if exc.returncode == 1: return missing
        detail = " ".join(exc.stderr.splitlines())
        P.append(f"{label}: git rev-parse failed for {recorded} (exit {exc.returncode}): {detail}")
        return ""
    # A commit that a worktree HEAD still holds (for example a tree that committed on from it) is not reflog-only.
    count = unreferenced_count(old, label, P, held)
    if count:
        return f"; old HEAD {recorded} now holds {count} commit(s) on no branch, remote or tag (reflog only)"
    return ""

def compare_worktrees(worktrees, W, P):
    rows = read_worktrees(P)
    if rows is None: return
    held = sorted({sha for _, sha, _, _ in worktrees if sha})
    for index, (raw, sha, detached, prunable) in enumerate(worktrees):
        path = os.path.realpath(raw)
        entry = rows.pop(path, None)
        if index == 0 or prunable: continue
        note = ""
        if entry is None:
            label = f"`{os.path.basename(path)}`: worktree {path}"
            W.append(f"{label} has no WORKTREE-REGISTER row")
        else:
            i, row = entry
            label = f"line {i}: `{row['Tree']}`"
            marked = bool(re.match(r"^(?:DETACHED\b|\(detached\))", row["Branch"], re.I))
            recorded, note = row["HEAD"], row["Note"]
            if marked != detached:
                actual = "detached" if detached else "on a branch"
                W.append(f"{label} recorded {row['Branch']}, now {actual}")
            elif detached and not sha.startswith(recorded.lower()):
                W.append(f"{label} recorded {recorded}, now {sha[:10]}" + old_head_note(recorded, label, P, held))
        if not detached: continue
        count = unreferenced_count(sha, label, P)
        if count is None: continue
        holds = re.search(r"\bHOLDS (\d+) commit", note)
        if count == 0 and holds and int(holds.group(1)) > 0:   # "HOLDS 0" is an accurate note
            W.append(f"{label}: stale HOLDS note ({holds.group(1)} recorded, now 0)")
        elif count and (not holds or int(holds.group(1)) != count):
            suffix = f", note says HOLDS {holds.group(1)} commits" if holds else ""
            W.append(f"{label}: {count} commit(s) on no ref{suffix}")
    for path, (i, row) in rows.items():
        W.append(f"line {i}: `{row['Tree']}` path {path} is not a linked worktree")

def ref_info(refs, named, I, P):
    origin = "refs/remotes/origin/"
    unnamed = sorted(ref[len(origin):] for ref in refs if ref.startswith(origin)
                     and ref != origin + "HEAD" and not named(ref[len(origin):]))
    if unnamed:
        I.append(f"origin branches the register never names ({len(unnamed)}): {', '.join(unnamed)}")
    empty = Counter()
    for ref, sha in refs.items():
        if ref.startswith(("refs/heads/", "refs/remotes/", "refs/tags/")): continue
        count = unreferenced_count(sha, f"ref `{ref}`", P)
        if count is None: continue
        if count:
            status = "registered" if named(ref) else "not registered"
            I.append(f"ref `{ref}` holds {count} commit(s) on no branch, remote or tag ({status})")
        else:
            empty["/".join(ref.split("/", 2)[:2])] += 1
    if empty:
        counts = ", ".join(f"{ns} {n}" for ns, n in sorted(empty.items()))
        I.append(f"{sum(empty.values())} other ref(s) outside refs/heads hold nothing off branches, remotes or tags ({counts})")

def main():
    if not os.path.isfile(reg):
        write([f"## P. INCOMPLETE", f"- the register is missing ({reg}); nothing compared"], 3)
    tip = git("rev-parse", "--verify", line + "^{commit}").strip()
    firstparent = set(git("rev-list", "--first-parent", tip).split())
    try:
        listing = git("for-each-ref", "--format=%(refname) %(objectname)")
    except subprocess.CalledProcessError as exc:
        detail = f"git for-each-ref failed (exit {exc.returncode}): " + " ".join(exc.stderr.splitlines())
        print(f"branch-drift: INCOMPLETE: {detail}", file=sys.stderr)
        write(["## P. INCOMPLETE", f"- {detail}"], 3)
    refs = dict(l.split(" ", 1) for l in listing.splitlines())
    local = {ref.removeprefix("refs/heads/"): sha for ref, sha in refs.items() if ref.startswith("refs/heads/")}
    wt_branch = {}
    worktrees = []
    # NUL separators keep worktree paths unquoted and mark block boundaries with an empty field.
    for block in git("worktree", "list", "--porcelain", "-z").split("\0\0"):
        if not block:
            continue
        worktree, *fields = block.split("\0")
        path = worktree[9:]
        wt_head = ""
        for field in fields:
            if field.startswith("HEAD "):
                wt_head = field[5:]
            elif field.startswith("branch refs/heads/"):
                wt_branch.setdefault(field[18:], []).append(path)
        prunable = any(field == "prunable" or field.startswith("prunable ") for field in fields)
        worktrees.append((path, wt_head, "detached" in fields, prunable))
    text = open(reg).read(); lines = text.splitlines()
    NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]*$")
    HEX = re.compile(r"\b[0-9a-f]{7,40}\b")
    SEP = re.compile(r"^\|[\s:|-]*$")
    def named(n):
        # A name ends at a non-name character, or at "." / "," not followed by a name character: prose punctuation
        # ends it, but "rel/9.9" is not satisfied by "rel/9.9.1" nor "fix/a" by "fix/a-2".
        return re.search(r"(?<![A-Za-z0-9._/-])" + re.escape(n) + r"(?![A-Za-z0-9_/-])(?![.,][A-Za-z0-9_/-])", text) is not None
    def is_anc(sha):
        r = subprocess.run(["git", "-C", repo, "merge-base", "--is-ancestor", sha, tip], capture_output=True, text=True)
        if r.returncode not in (0, 1):
            P.append(f"git could not check ancestry of {sha} against {tip} (exit {r.returncode}): {r.stderr.strip()}")
            return None
        return r.returncode == 0
    def landed_on(sha, word):
        # The same rule as the scheduler's landed_on(): landed = an ancestor of the line that is off its first-parent
        # chain (merged in through a merge) or recorded LANDED. Bare ancestry is not a landing: a branch on the chain
        # was created from a line commit, or fast-forwarded onto it.
        return is_anc(sha) and (sha not in firstparent or word == "LANDED")
    A, B, C, D, E, F, G, M, I, P = ([] for _ in range(10))
    W, O = [], []
    compare_worktrees(worktrees, W, P)
    known6 = set()
    seen6 = False
    rows = []; sect = None; head = None; per_table = {2: 0, 3: 0}; seen_table = set()
    for i, l in enumerate(lines, 1):
        if l.startswith("## "):
            m = re.match(r"^## (\d+)\.", l)
            sect = int(m.group(1)) if m else None
            head = None
            if sect == 6:
                seen6 = True
            continue
        if sect == 6 and l.startswith("Known:"):
            known = re.match(r"^Known: (\S+) DETACHED(?=[ ,]|$)", l)
            if not known or not NAME.fullmatch(known.group(1)):
                P.append(f'line {i} (§6): a Known: line not of the form "Known: <worktree> DETACHED …": {l[:60]!r}')
            else:
                known6.add(known.group(1))
        if sect not in (2, 3): continue
        if not l.startswith("|"):
            if l.lstrip().startswith("|"):
                P.append(f"line {i} (§{sect}): indented table row")
            continue
        if SEP.match(l): continue
        cells = [c.strip() for c in l.strip()[1:].removesuffix("|").split("|")]
        if head is None:
            head = cells; seen_table.add(sect)
            missing = [c for c in ("Branch", "sha", STATE_COL[sect], "Owner") if c not in head]
            if missing: P.append(f"line {i} (§{sect}): the table header has no {', '.join(repr(c) for c in missing)} column")
            continue
        if missing: continue   # already reported for this header
        if len(cells) != len(head):
            P.append(f"line {i} (§{sect}): {len(cells)} cells under a {len(head)}-column header: {cells[0][:60]}"); continue
        row = dict(zip(head, cells))
        names = [n.strip() for n in row["Branch"].split(",")]
        bad = [n for n in names if not NAME.match(n)]
        if bad: P.append(f"line {i} (§{sect}): not a branch name: {', '.join(repr(b) for b in bad)}"); continue
        sh = row["sha"]
        shas = HEX.findall(sh)
        if not shas and sh not in ("—", "-", ""):
            P.append(f"line {i} (§{sect}): invalid sha cell {sh[:40]!r}")
            continue
        if shas and len(shas) != len(names):
            P.append(f"line {i} (§{sect}): {len(names)} branches but {len(shas)} shas: {row['Branch'][:60]}"); continue
        state = row[STATE_COL[sect]]; word = (state.split() or [""])[0].strip("*:(").upper()
        if row.get("Owner") in ("", "-", "—") and word not in LANDED_OK:
            O.append(f"line {i}: `{names[0]}` ({state[:40]}) has no owner")
        rows.append((i, sect, names, shas or [None] * len(names), word, state)); per_table[sect] += 1
    for s in (2, 3):
        if s not in seen_table: P.append(f"§{s}: no table found (sections renumbered or removed?)")
        elif per_table[s] == 0 and not any(p.startswith("line") and f"(§{s})" in p for p in P):
            P.append(f"§{s}: the table has no rows")
    if not seen6:
        P.append('§6: no "## 6." section found (sections renumbered or removed?)')
    detached_worktrees = [(path, wt_head, prunable) for path, wt_head, detached, prunable in worktrees[1:] if detached]
    name_counts = Counter(os.path.basename(path) for path, _, _ in detached_worktrees)
    for path, wt_head, prunable in detached_worktrees:
        name = os.path.basename(path)
        if prunable:
            G.append(
                f"`{name}`: detached worktree registered at {path}, but its directory is gone; "
                f"prune the registration with scripts/worktree-cleanup.sh --path {path} (dry run, then --execute) or git worktree prune"
            )
            continue
        if not seen6:
            continue
        status = subprocess.run(
            ["git", "--no-optional-locks", "-C", path, "status", "--porcelain", "--untracked-files=all"], capture_output=True, text=True
        )
        if status.returncode != 0:
            P.append(f"detached worktree {path}: git status failed (exit {status.returncode}): {status.stderr.strip()[:120]}")
            continue
        n = len(status.stdout.splitlines())
        if not n:
            continue
        k = name_counts[name]
        if k > 1:
            G.append(
                f"`{name}`: detached at {wt_head[:10]}, {n} uncommitted path(s), worktree {path}; "
                f"{k} detached worktrees share this name, so a §6 Known: line cannot identify it"
            )
        elif name not in known6:
            G.append(f"`{name}`: detached at {wt_head[:10]}, {n} uncommitted path(s), worktree {path}; no §6 Known: line")
    rowstate = {}; compared = 0; nosha = 0
    for i, sect, names, shas, word, state in rows:
        for n, s in zip(names, shas):
            full_ref = n.startswith("refs/") and not n.startswith("refs/heads/")
            if full_ref:
                # Require the exact name too: rev-parse can fall back to a branch named refs/...
                try:
                    actual = git("rev-parse", "--verify", "--quiet", n + "^{commit}").strip() if n in refs else None
                except subprocess.CalledProcessError as exc:
                    if exc.returncode != 1:
                        detail = " ".join(exc.stderr.splitlines())
                        P.append(f"line {i}: git rev-parse failed for {n} (exit {exc.returncode}): {detail}")
                        continue
                    actual = None
                if actual is None:
                    if word not in ABSENT_OK: B.append(f"line {i}: `{n}` has a row ({state[:40]}) but no such ref")
                    continue
            else:
                rowstate.setdefault(n, (i, word))
                actual = local.get(n)
                if actual is None:
                    if word == "PRE-REGISTERED" and s is None:   # registered before it is cut: expected, not drift
                        I.append(f"line {i}: `{n}` is PRE-REGISTERED and not yet created (no local branch, no recorded sha)")
                    elif word not in ABSENT_OK: B.append(f"line {i}: `{n}` has a row ({state[:40]}) but no local branch")
                    continue
                if word in ABSENT_OK:
                    F.append(f"line {i}: `{n}` is marked {word} but the branch exists @ {actual[:10]}"); continue
                if word == "LANDED" and is_anc(actual) is False:
                    F.append(f"line {i}: `{n}` is marked LANDED but is not an ancestor of {line}")
            if s is None: nosha += 1; continue
            compared += 1
            if not actual.startswith(s):
                msg = f"line {i}: `{n}` recorded {s}, now {actual[:10]} ({word})"
                (M if word in MOVE_OK else C).append(msg)
    for n, sha in sorted(local.items()):
        # A name outside the §2/§3 tables (§4's prose list) registers only a branch that holds nothing off the line.
        prose_only = named(n) and n not in rowstate and not PROTECTED.match(n) and is_anc(sha) is False
        if not named(n) or prose_only:
            A.append(f"`{n}` @ {sha[:10]}" + (f" (worktree {', '.join(wt_branch[n])})" if n in wt_branch else "")
                     + (" (named only outside the §2/§3 tables, and holds commits not on the line)" if prose_only else ""))
            if n in wt_branch: E.append(f"`{n}`: worktree {', '.join(wt_branch[n])}")
            continue
        if PROTECTED.match(n) or is_anc(sha) is not True: continue
        st = rowstate.get(n, (None, None))[1]
        landed = landed_on(sha, st)
        if landed is None: continue
        if st is None or st in LANDED_OK:   # prose-only (§4's landed list) or a state where landed is expected
            if st in ("SUPERSEDED", "BACKUP") and landed: I.append(f"`{n}` ({st}) is landed: a delete candidate")
            continue
        if not landed:
            I.append(f"`{n}` ({st}) sits on {line}'s first-parent history: created from the line, or landed by fast-forward")
        elif st in ACTIVE:
            D.append(f"`{n}` is landed (merged into {line}, not on its first-parent history) but its row says {st}")
        else:
            D.append(f"`{n}` is landed (an ancestor of {line}) but its row says {st}")
    ref_info(refs, named, I, P)
    body = [f"- line {line} = {tip[:10]} (local ref); {len(local)} local branches; {len(rows)} rows read; "
            f"{compared} ref/sha pairs compared; {nosha} rows with no sha", ""]
    def sec(title, items):
        body.append(f"## {title} ({len(items)})")
        body.extend(f"- {x}" for x in items) if items else body.append("- none")
        body.append("")
    sec("P. INCOMPLETE: what could not be read (fix it; exit 3)", P)
    sec("A. Local branches the register never names", A)
    sec("B. Rows whose branch or ref does not exist locally (state not DELETED)", B)
    sec("C. Recorded sha differs from the branch or ref (any state but FLYING / APPROACH)", C)
    sec("D. Landed by measurement, row not LANDED / DELETED / superseded / backup / PROTECTED", D)
    sec("E. Worktrees on a branch the register never names", E)
    sec("F. Row state contradicts git (DELETED but present; LANDED but not an ancestor)", F)
    sec("G. Dirty detached worktrees with no §6 Known: line", G)
    sec("W. Worktree register", W)
    sec("O. Rows with no owner (state not landed, deleted, superseded, backup or protected)", O)
    sec("M. Moved since recorded (FLYING / APPROACH rows; exit unaffected)", M)
    sec("I. Information (exit unaffected)", I)
    for x in P: print(f"branch-drift: INCOMPLETE: {x}", file=sys.stderr)
    write(body, 3 if P else (1 if (A or B or C or D or E or F or G or W or O) else 0))
try:
    main()
except SystemExit:
    raise
except Exception as exc:   # a tool failure is an incomplete report (exit 3), never a stale file or a drift-looking 1
    detail = exc.stderr.strip() if isinstance(exc, subprocess.CalledProcessError) and exc.stderr else repr(exc)
    print(f"branch-drift: INCOMPLETE: tool error: {detail}", file=sys.stderr)
    try:
        write(["## P. INCOMPLETE", f"- the tool failed before comparing: {detail}"], 3)
    except SystemExit:
        raise
    except Exception:
        traceback.print_exc(); sys.exit(3)
PY
