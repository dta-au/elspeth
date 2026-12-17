# Integration tools

Tools that the integration lead, the register keeper and every agent run against a
lane folder. `scheduler.py` and `branch-drift.sh` are read-only: they measure; they
never merge, push, fetch, write a ref or edit a register. `checkins.py set` writes
the check-in file it is given, `register_edit.py` writes the register file it
is given, and `records.py` appends to the ledger or log file it is given.
`booking_check.py` writes nothing when run without `--collect`. None is part of
the product. `.dockerignore` keeps this folder out of the image, and the default
`pytest tests/` selection does not reach it.

| Tool | What it does |
|---|---|
| `scheduler.py` | Landing scheduler. Reads the branch and work-package registers and the `scheduler/*.tsv` side files, runs trial merges in a private object store, and writes `REPORT.md`, `ALERTS.tsv`, `TRANSITIONS.txt` and `last-run.json` into `<lane>/scheduler/`. |
| `branch-drift.sh` | Compares `BRANCH-REGISTER.md` with local branches and worktrees and writes `BRANCH-DRIFT.md` beside the register. The scheduler runs it on a private copy of the register and folds its sections in as `DRIFT-*` alerts. |
| `checkins.py` | Updates a named agent's check-in row or lists overdue check-ins. |
| `register_edit.py` | Updates, inserts or repairs one row in a Markdown register. |
| `records.py` | Appends a stamped line to a ledger or a verbatim entry to a log and prints the line numbers to cite; checks that a quote occurs byte for byte. |
| `booking_check.py` | Finds test files missing from a booking that import or patch modules changed by a branch. |

The inputs and the exit codes are described in each tool's own header.

## checkins.py

`set --file PATH --agent NAME --doing TEXT [--every MIN]` updates the agent's
work and check-in times and prints the row before and after. Both times come
from the local clock. The next check-in is due in 30 minutes by default.
`--stood-down WORD` in place of `--doing` records a stand-down and its reason.
An exclusive `PATH.lock` protects the read, edit, and atomic replacement.

`overdue --file PATH` reads without a lock, skips stood-down agents, and lists
overdue or unreadable deadlines and a summary. A deadline cell starts with
`YYYY-MM-DD HH:MM` and a zone word, read as local time; a note may follow it
after a space. Anything else is unreadable. It uses the local clock by
default. The controls can give it `--now ISO`.

Exit 0 means success, 1 means overdue rows, 2 means a usage error, and 3 means
an unreadable or invalid file or deadline, or a tool error.

## register_edit.py

Every operation takes `--file PATH` and optionally `--section S`. The section
matches the first token of a heading, with an optional trailing dot. Select a
section when the file has multiple tables.

- `set --key K --column NAME --value V` changes one cell. With `--keep-before`
  the cell becomes `V Before: <old text>` (just `V` when the old cell is empty).
  `--replace OLD --with NEW` replaces a substring that occurs exactly once.
- `add --after K --cell COL=VAL …` inserts a complete row immediately after
  the anchor.
- `rewrite --line N --key K --cell COL=VAL …` repairs a row whose raw line
  starts with `| K |`. Supply every column for `add` and `rewrite`.

`--key-column NAME` overrides the first column as the key. `set --key-token K`
and `add --after-token K` match a whole whitespace-separated token instead of
the full cell. Only the header and the edited row are validated because a
register can contain unrelated malformed rows. `--cell COL=` writes an empty
cell; `--value` must be nonempty.

Supplied text must not contain a pipe: `--value`, `--replace`, `--with`, each
`--cell` value, and every key or anchor (`--key`, `--key-token`, `--after`,
`--after-token`). A pipe, a newline or a carriage return is a usage error
(exit 2). `branch-drift.sh`, `scheduler.py` and `checkins.py` read the same
registers and split cells on every pipe, so an escaped pipe written by this
tool would give them an extra cell. A cell that already holds `\|` is read as
a literal pipe and written back escaped, so editing another cell of its row
leaves it intact.

`--file` must not be a symlink (exit 3, before the lock is taken). An
exclusive lock on `PATH.lock` protects the atomic edit. Each operation prints
the old and new row only after the file has been replaced.

Exit 0 means success, 2 means a usage error, and 3 means a refused edit, an
unreadable file, or a tool error.

## The integration line

The scheduler and branch drift tools find the line from one git config key in the main checkout:

```bash
git config elspeth.integrationBranch integration/<version>
```

`scripts/worktree-cleanup.sh` reads the same key. `--line REF` overrides it; with
neither, both tools refuse with exit 2.

## Flags

`scheduler.py --lane DIR [--repo PATH] [--line REF] [--drift PATH] [--landing-wt PATH] [--runs-glob GLOB] [--tmp DIR] [--now ISO] [--check]`

| Flag | Default and refusals |
|---|---|
| `--lane DIR` | Required: the lane folder. Missing or not a directory: exit 2. |
| `--repo PATH` | The main checkout (the first `git worktree list` entry) of the repository holding the current directory. Outside a repository: exit 2. |
| `--line REF` | `git config elspeth.integrationBranch`, read in `--repo`. Unset: exit 2. |
| `--drift PATH` | `branch-drift.sh` beside `scheduler.py`. |
| `--landing-wt PATH` | No default. Absent: the report says "landing worktree: not given" and nothing is measured against a line-to-be. Not a directory, or not the top of a git worktree whose HEAD resolves: exit 2. |
| `--runs-glob GLOB` | No default. Absent: the report says the windows are "not measured". Given: the report states how many files matched. |
| `--tmp DIR` | `~/.pt/scheduler`, created if absent. Each run works in its own `run-*` child and removes it at the end; nothing else under `--tmp` is touched. |
| `--now ISO` | Now. An ISO-8601 time with a UTC offset to judge ages against. |
| `--check` | Parses the lane files only (the registers and `scheduler/*.tsv`): it does not resolve the line, run drift or read run results. Writes nothing to the lane folder (it may create `--tmp`, as above). Exit 0 or 3. |

Exit: 0 no open alert; 1 at least one open alert; 2 usage (any flag given an empty
value included); 3 incomplete (unreadable input such as an invalid `sha` cell or an
indented register table row, a git or tool failure, a failed runtime control, or
inputs that moved during the run). A full run first replaces `REPORT.md` and `last-run.json`
with a "no result yet" stub, which its normal end overwrites; a run that stops early
leaves the stub, never the previous result. On an incomplete measurement (exit 3
with a full report), alerts whose inputs could not be read become `unknown`. After a
tool crash, `ALERTS.tsv` is left as it was (the next run reads it as its baseline)
and `REPORT.md` is the stub.

`LANDING-BASE-STALE` alerts when the landing HEAD and the line tip diverge from
a shared merge base. The landing was prepared on an older line tip. If they
have no merge base, the scheduler reports both tips and exits 3.

`branch-drift.sh --register FILE [--repo PATH] [--line REF]`

| Flag | Default and refusals |
|---|---|
| `--register FILE` | Required: the `BRANCH-REGISTER.md` to compare. Missing: exit 2. |
| any flag | Given with no value, or with an empty one: exit 2, never 1 (the drift code). |
| `--repo PATH` | As for the scheduler. |
| `--line REF` | As for the scheduler. |

Exit 0 means no drift, 1 means drift (sections A-G have entries), 2 means a usage
error, and 3 means the report is incomplete (section P). Sections M and I never
change the exit code.

Section G lists dirty detached worktrees outside the main checkout whose exact
name has no §6 entry of the form `Known: <worktree-name> DETACHED`, with a space,
comma, or end of line after `DETACHED`. Untracked files always count, whatever
the git config says. A dirty detached worktree whose directory name another
detached worktree shares is listed whatever §6 says, since one name cannot
identify it. A detached worktree whose directory is gone (git marks it
prunable) is listed too, with how to prune it. A `git status` that fails on a
worktree that is still present makes the report incomplete (exit 3).

Known limits: a locked detached worktree is not yet distinguished. Git never
marks a locked worktree prunable, so one whose directory is removed makes the
report incomplete (exit 3), and a prunable worktree whose directory still
exists is reported as gone. A locked detached worktree inside the main
checkout whose `.git` file is deleted is read as CLEAN even with uncommitted
work: git status climbs to the main checkout. None of these cases existed as of
2026-12-14 (no locked worktrees).

## The lane folder

The lane folder lives outside the tracked tree (by convention under the
gitignored `.claude/lanes/<run>/`). It holds data and configuration only; the
tools live here.

```text
.claude/lanes/<run>/
  BRANCH-REGISTER.md           §1 landing order; §2 branches (Branch, sha, State, Owner); §3 dispositions
  BRANCH-DRIFT.md              written by branch-drift.sh
  WP-REGISTER.md               the "## Register" table of WP-* work packages
  scheduler/edges.tsv          ordering edges between packages: file, behaviour, capacity
  scheduler/holds.tsv          open holds; bookings.tsv: booked windows; acks.tsv: acknowledged alerts
                               (booking kinds: landing, run, evidence, external; any other is exit 3)
  scheduler/pins.tsv           pin classes: soft, broad, hard, info
  scheduler/STATUS-<owner>.tsv one per owner: the tips and ready ETAs of the branches it owns in §2
  scheduler/REPORT.md          written by the scheduler, with ALERTS.tsv, TRANSITIONS.txt, last-run.json
```

## What "landed" means

A branch is landed on the line when its tip is an ancestor of the line **and**
either the tip is not on the line's first-parent chain (a merge brought it in) or
§2 records it as LANDED. Bare ancestry is not a landing: a branch whose tip is a
line commit (cut from the line with no commits of its own, or fast-forwarded
onto it) sits on the first-parent chain and counts as landed only once it is
recorded. Both tools apply this rule;
`branch-drift.sh` reports a branch on the chain in section I, not as landed.

For detached worktrees, `scripts/worktree-cleanup.sh` treats a worktree as landed
when its HEAD is an ancestor of the base.

## Tests

From the repository root:

```bash
python -m pytest .agents/integration/tests -n 0
```

This runs:

- `test_scheduler.py`: the scheduler's control harness (`scheduler_controls.py`), then its mutants;
- `test_branch_drift.py`: the drift control harness (`drift_controls.py`), then its mutants;
- `test_checkins.py`: the check-in control harness (`checkins_controls.py`), then its mutants;
- `test_register_edit.py`: the register editor control harness (`register_edit_controls.py`), then its mutants;
- `test_private_text.py`: tracked text under this folder and `docs/maintainer` names no
  home path, runtime `$HOME`, or concrete lane or worktree folder.

Each wrapper takes the expected names from the harness's own `--list`, so a case or
mutant that errors, is skipped, or is listed but not run fails the test. One deleted
from the file is not detected: `--list` reads the same file. The harnesses also run
on their own; give them absolute tool paths, since some controls run the tool from
another directory. From the repository root, for example:
`python .agents/integration/tests/scheduler_controls.py --scheduler
"$PWD/.agents/integration/scheduler.py" --drift
"$PWD/.agents/integration/branch-drift.sh" --work <empty dir> [--only CASE]`. Every
harness lists its names with `--list`, and `tests/mutants.py` takes
`--tool scheduler|drift|checkins|register-edit`. A mutant whose anchor is not found exactly once, or whose
kill is a crash, counts as surviving. A crash is read from the whole output of every
run in the control case (a Python traceback, a compile error, or the tool's
crash-handler line), not from the tail the harness prints; a run that drives the tool
into its crash handler on purpose is marked so and checks that crash itself.
`test_scheduler.py` and `test_branch_drift.py` each plant a long-message crash to
prove the detector still sees one.

Lint is the repository's ruff configuration; `print` is allowed here (T20), since it
is how these CLIs report.

### Which gates a change here needs

A test change outside every gate root does not need `tests/unit/elspeth_lints`; a
test change under `tests/` does. This folder is outside them all:

- the masquerade AST gate scans `src/elspeth`, `tests`, `scripts` and
  `elspeth-lints/src` (`SCAN_SUBDIRS` in
  `elspeth-lints/src/elspeth_lints/rules/masquerade/metadata.py`);
- the stable-AST corpus is `src`, `elspeth-lints/src` and `tests` (`CORPUS_ROOTS`
  in `tests/unit/elspeth_lints/test_stable_ast_dump.py`);
- `testpaths = ["tests"]` in `pyproject.toml`, and pytest does not recurse into
  dot-directories, so only an explicit path collects these tests.

## records.py

`ledger --file PATH --text TEXT` appends one line stamped from the local clock and
prints `<file>:<line>`. `log --file PATH --head TEXT --quote LINE...` appends a
stamped header and one `> LINE` per quote, copied byte for byte, and prints
`<file>:<first>-<last>`. Cite those numbers, never ones worked out by hand. Both
take an exclusive `PATH.lock`, never create the file, and refuse with no cite
(exit 3) unless the old content is an exact prefix of the file after the append.
A ruling line that carries an embedded `RECORD (` note is refused (exit 2).

`quote --file PATH TEXT` exits 0 only when TEXT occurs exactly, whitespace
included. When it matches only with whitespace collapsed, it prints the exact
line to copy and still exits 1.

## booking_check.py

```bash
booking_check.py [--repo PATH] --base REF --tip REF [--selection FILE]
                 [--leg FILE ... --runner PATH] [--collect]
```

`--repo` defaults to the current directory's repository. Supply `--selection`,
at least one `--leg`, or both. Each leg file represents one runner call. List
one test file or pytest node ID per line in each file. Blank lines and lines
beginning with `#` are ignored, and each file needs at least one entry. The
booking covers the union of the files from all inputs. Node IDs book the
whole file. Every `::` part of a node ID needs a name. The checker does not
verify that the node exists inside the file. A selected file absent at TIP is
reported as `NOT-AT-TIP` without changing the exit code. A trial merge may
contain the file. Any character below U+0020 or equal to U+007F anywhere in an
entry, including in its node suffix, gives exit 2.

`--runner PATH` is required with `--leg`. The checker reads the default from
active runner lines that compare `$#` with `${MAXPATHS:-N}` using `test`,
`[ ]`, `[[ ]]` or `(( ))`. Here-strings (`<<<`) open no body. For a
here-document with a single- or double-quoted delimiter (`<<'WORD'` or
`<<"WORD"`), the checker skips the body through the first line exactly equal
to `WORD`, with no added leading or trailing whitespace. Spaces or tabs
between `<<` and the quote are allowed. The delimiter must be one nonempty
quoted word without backslashes. The checker reads body lines literally,
without expansion or backslash-newline folding. Unsupported forms
such as `<<WORD`, `<<-END` and `<<\WORD`, or multiple openers on one line,
give exit 3 with `runner contains an unsupported here-document form; cap undetermined`.
An unterminated quoted body also gives exit 3. The checker requires at least one
active comparison, and all defaults must agree. The last exact
`MAXPATHS=<digits>` line in `run.conf` beside the runner overrides the default.
Every non-comment line containing `MAXPATHS` in `run.conf` must use that exact
form. A missing or conflicting default, a malformed override, or a missing,
unreadable or non-UTF-8 runner or `run.conf` gives exit 3. The checker reads the
files as text. `RUNNER CAP` reports the cap and where it came from. Each leg
entry counts as one argument against that leg's cap, including repeated paths
and multiple node IDs in one test file. `LEG-OVER-CAP` reports each leg that
exceeds the cap. The summary counts over-cap legs, and they give exit 1 even
when the diff contains no source Python changes.

The checker reports changes to Python modules under `src/` and
`elspeth-lints/src/` from the merge-base of BASE and TIP to TIP. Deleted source
files, including the old sides of renames, appear as `DELETED` and their
modules still match imports and patches. The checker reads Python files under
`tests/` and source package initializers from TIP's Git objects. It reads touched
modules from the merge-base and TIP to check for import-time effects. Any Git
entry with mode `120000` under `tests/` or either source root in those two trees
gives `SYMLINK path` and exit 3 before Python parsing or pytest collection.
This includes symlinks to directories and names without a Python extension.

Test file basenames match pytest's default patterns, `test_*.py` and
`*_test.py`. Python files under `tests/` outside those patterns are helpers,
with `conftest.py` handled separately. Each ancestor `__init__.py` under
`tests/`, including one in a file's own directory, counts as an implicit
import of that test package and can serve as a helper.

- **DIRECT** lists test files that import a changed module, including through
  a **RE-EXPORT**. An explicit `from P import n` or `from P import n as m` counts
  when any module on a re-export chain for `P.n` is touched. The checker considers
  every binding of `n` and every module on its chain, from `P/__init__.py` through
  any intermediate packages to the final module. Each touched module `M` adds a
  `via re-export P.n -> M` note, including when an ordinary import also makes the
  test DIRECT. Missing DIRECT files give exit 1.
- **ONE-HOP** lists test files that reach a changed module through one
  helper under `tests/` that imports or patches it.
- **CONFTEST** lists `conftest.py` files that import or patch a changed module,
  or reach it through one helper. Each entry shows its directory and the
  booked files in that directory or below. An entry with no booked files is
  flagged.
- **PATCH-TARGET** lists test files that patch a changed module by dotted
  path. Each hit shows the file and line, patched path, and touched module. A
  DIRECT file shows its hits under DIRECT as `also patches` notes. Missing
  PATCH-TARGET files affect the exit code just like missing DIRECT files.
- **PACKAGE-EXEC** lists tests whose imports load a source `__init__.py` that
  imports a touched module, possibly through other source initializers. Each
  route shows the initializer and any touched modules it reaches. A route
  that reaches a module with a SIDE-EFFECT change makes the entry `BLOCKING`.
  When any source module is touched, a test that imports an UNDECIDABLE
  package, a name below it, or an initializer that loads it is labelled
  `BLOCKING (undecidable P)` even when no route to a touched module is known.
  This rule also applies to DIRECT and PATCH-TARGET files, which are omitted
  from PACKAGE-EXEC in other cases. A missing blocking entry gives exit 1 and
  contributes to `package-exec blocking missing` in the summary. Other
  PACKAGE-EXEC entries are informational.

DIRECT, ONE-HOP, PATCH-TARGET and PACKAGE-EXEC show booked and unbooked
entries and counts by area. `MISSING` marks the unbooked entries.

SIDE-EFFECT compares the top-level statements at the merge-base and TIP as
multisets. Each identity combines an AST dump without locations and the
resolved origins of its decorators in that ref's file. An absent file
contributes no statements. Moving a statement preserves its match when its
identity stays the same. Changing the identity removes the old statement and
adds the new one. `SIDE-EFFECT` reports each changed side effect with its kind
and line on TIP for additions or the merge-base for removals.

For every changed module, an unresolvable decorator on a function or class at
any depth in either version of the file is also a side effect. This applies
to the merge-base version of a deleted module and to decorators on statements
that match across both versions. The checker reports
`SIDE-EFFECT M: unresolvable decorator <expr> at line N` with the decorator
expression and its line. `SIDE-EFFECT MODULES` counts touched modules with
at least one side effect under either rule.

The checker treats statements that only bind names under these rules as
definitions.

- Imports, `type` aliases, docstrings, `pass` and a bare `...` are definitions.
- Assignments, including annotated and augmented assignments, are definitions
  when every target is a name or a tuple or list of names. The value can be
  any expression, including a call such as `R = make()`. Deleting plain
  names is also a definition. Assigning to or deleting a subscript or
  attribute is a side effect.
- A `def` or `async def` is a definition if every decorator is pure. A
  `class` also needs a body containing only definitions and no
  `metaclass=` keyword.
- An `if`, `try` (including handlers, `else` and `finally`), `for`, `async for`
  or `while` is a definition when every body contains only definitions,
  recursively. A `for` or `async for` target must be a name or a tuple or list
  of names. A decorated function or class at any depth in a loop body makes
  that loop a side effect.

Every other statement is a side effect, including bare calls, other
expression statements, `with`, `assert`, `raise` and `match`.

A decorator is checked by its expression, or by its callee for a call such
as `@dataclass(frozen=True)`. The checker resolves imports and aliases in
the module's own file on the side of the diff where the statement occurs.
It resolves relative imports from the file's source package to absolute
origins.
Only these origins are pure.

- `dataclasses.dataclass`
- `typing.final`, `typing_extensions.final`, `typing.override` and
  `typing_extensions.override`
- `functools.wraps`, `functools.lru_cache`, `functools.cache` and
  `functools.cached_property`
- `contextlib.contextmanager` and `contextlib.asynccontextmanager`
- `abc.abstractmethod`
- The builtins `property`, `staticmethod` and `classmethod`

For example, `from dataclasses import dataclass as dc` gives `@dc` the origin
`dataclasses.dataclass`. `import functools as ft` gives `@ft.wraps` the origin
`functools.wraps`. In a file in `package`, `from .first import register` gives
`@register` the origin `package.first.register`. A module name bound more
than once or bound by something other than an import has no import origin.
A star import leaves module origins uncertain. A bare builtin is available
when the name is unbound throughout the module and the enclosing class body.
An assignment, augmented assignment, `del` or `for` target that modifies an
attribute of an import-bound name anywhere in the file makes every decorator
resolved through that name unresolvable. Unresolved decorators and decorators
from other origins make the decorated statement a side effect. Inside a
function, parameters and other local bindings can shadow module origins.

A method's `@x.setter`, `@x.getter` or `@x.deleter` is pure when an earlier
method in the same class bound `x` using pure `property`, with no intervening
rebinding. An earlier class-local import can supply a decorator origin.
Bindings that might come from a preceding conditional suite are unresolved.

A constructor or other function called while binding a name can itself
register an object, write a file or set an environment variable. The checker
cannot see those effects statically. The same limit applies to registration
through a base class's `__init_subclass__`.

The stop rule resolves the import forms found in repository source and fails
closed on the unsupported forms described here. Re-export bindings include
explicit from-imports and module imports anywhere in an initializer. Relative
imports resolve from the source package. Both `import X` and `import X.Y` bind
`X` to module `X`. An aliased module import binds the alias to the full module.

The checker reports `UNDECIDABLE P: <construct> at line N` for these cases.

- A star import in `P`'s initializer creates no tracked re-export bindings.
- `from X import a` in `P`'s initializer is undecidable when `X.a` is a module
  and `X`'s initializer also imports a binding for `a` from elsewhere.
- A chain that cycles or would require more than 20 binding steps makes its
  starting package undecidable. The origins visited up to that point still
  count for re-export matches.

The checker ignores module-level `__getattr__` lazy exports and attribute
access such as `import P` followed by `P.n`. The controls exercise the stop
rule. Mutants cover rules where a one-change regression exists. Each mutant
must match the real tool's exit on one fully booked, within-cap runner leg,
finish with a valid summary, and emit no traceback or syntax error on that
sanity call before its named control checks for the regression.

The import lists count import statements, including relative imports and
imports inside functions or conditional blocks. Dynamic imports such as
`importlib.import_module()` are ignored. Patch detection scans every Python file
under `tests/`.
It counts `patch(...)`, `patch.object(...)`, `patch.multiple(...)`, the
equivalent `X.patch` forms, and `X.setattr(...)` and `X.delattr(...)` for any
receiver `X`. Aliases from `from unittest.mock import patch as N` and
`from mock import patch as N` also count for `N(...)`, `N.object(...)`, and
`N.multiple(...)`. The first positional argument or `target=` must be a string
constant equal to the touched module or starting with its name followed by a
dot. Computed targets, including f-strings, are ignored. The AST count for
missing DIRECT, ONE-HOP, and PATCH-TARGET files includes `test*` functions and
methods inside nested `Test*` classes.

Without `--collect`, the checker writes nothing. `--collect` executes test
imports and can write whatever those imports write. It requires the working
tree's HEAD to match TIP and reports pytest collection counts for missing DIRECT,
ONE-HOP, and PATCH-TARGET files using the default markers, `-m timing_sensitive`,
and `-m testcontainer`. An empty set of missing test files gives three zero
counts without invoking pytest.

- **0** means the diff touched source Python, every blocking file is booked,
  and all legs fit within the runner cap.
- **1** means a DIRECT, PATCH-TARGET or blocking PACKAGE-EXEC file is missing,
  or a leg exceeded the runner cap. ONE-HOP and CONFTEST are informational.
- **2** means invalid arguments, a bad ref, a bad selection or leg file, or
  the wrong worktree for `--collect`.
- **3** means a symlink under `tests/` or a source root, no test files under
  `tests/` at TIP, unparseable Python in a scanned test or source file, a Git
  failure, failed collection, or an undetermined runner cap.
- **4** means the diff touched no source Python files and the import and patch
  scan did not run. An over-cap leg still gives exit 1 if the check completed.
