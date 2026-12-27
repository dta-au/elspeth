# Lane process

How the maintainer's agent sessions (lanes, the integrator and their
subagents) work together. Contributors outside that workflow do not need it.
[AGENTS.md](../../AGENTS.md) binds every session and comes first; the
[integration book](integration-book.md) has the full rules for roles, landing
and the shared machine.

## Process rules (standing)

These bind every session, including multi-session agents that inherit work
from another session.

- Never add `timeout` wrappers to lane runners. To bound a wait, use
  `scripts/wait-for --max-wait`, which reports and leaves
  the run alone.
- Change a runner script by writing the new version to a file in the same
  directory and `mv`-ing it over the old one; never edit a running script in
  place.
- Justify and concur: a destructive action on something you do not own or
  cannot cheaply undo (killing another session's processes, deleting its
  worktrees or branches, changing shared state) needs a stated case (the
  exact command; why it is required, correct and proportionate, with the
  evidence for each fact) and a second agent's independent re-check and
  concurrence before it runs. Your own cheaply reversible actions, such as
  stopping your own run with `scripts/stop-run`, need
  neither. It never unlocks an action the harness classifier refuses, and it
  does not replace the operator go-ahead that destructive shared-state
  actions need (see [Project delivery posture](../../AGENTS.md#project-delivery-posture)).
  The full exchange and a template are in the
  [integration book](integration-book.md), section 8.
- Briefs for external review agents (e.g. Codex) must be read-only. No write
  or test steps.
- Pin cleanup is 'clean as you go', not a separate removal project.
- Before writing a memory rule, check whether another session already
  recorded it.

## Validation evidence

- Evidence comes from the MERGED tree, not the pre-merge branch. Stack, then
  gate: each landing runs the integrator's landing gates on the merged tree,
  and the full suite, the PostgreSQL (`-m testcontainer`) and
  timing-sensitive selections, the death matrix
  (`tests/e2e/recovery/*_process_death_matrix*.py`) and the WS5 depth-5
  resume test (`tests/e2e/recovery/test_depth5_resume_post_settlement.py`)
  run once, on the stacked release branch, before it is pushed for release.
  Do not rerun the full suite after every merge.
- Ready reports cite gate, mutation and those suite results from the tree
  they ran on.
- Re-check any cited `file:line` references, since the merge may have moved
  them.

## Subagent reports and lane files

- Coordination and lane state go under `.claude/lanes/<run>/` — the lane
  folder convention (integration book, section 5), already gitignored and
  named in AGENTS.md § Commit Hygiene as never-stage.
- A review, an inventory, a design note or an evidence bundle is a local
  file: it goes to the lane folder. The planning and review paths under
  `docs/` (`docs/development/`, `docs/plans/`, `docs/design/`,
  `docs/reviews/` and others) are gitignored. A deliverable meant to be
  tracked goes only to a path that `git check-ignore -v <path>` shows is not
  ignored (no output). `scratch/` and `.scratch/` are ignored too and have
  swallowed a finished report before.
- Dispatch to an agent type that can write. A read-only type must answer
  inline, so either scope its brief narrow enough to survive the channel or
  pick a different type.
