# How we run integration

This book describes how the maintainer's own agent sessions build, test, land
and release ELSPETH. Outside contributors need only
[AGENTS.md](../../AGENTS.md) and [CONTRIBUTING.md](../../CONTRIBUTING.md).

It describes one working model: one **integration monitor** for the whole
project, one **branch lead** for each release line, and a tightly bound scope
for each release. It replaced a larger organisation with separate roles for
traffic control, architecture, policy, tooling and quality sign-off. That
organisation landed many packages, and spent too much of its effort on
coordinating itself.

## 1. How to use this book

Read the short version at the start of a session and after a context
compaction. Before a step, read the section that the step needs. AGENTS.md
binds every session and comes first. A newer decision of the maintainer wins
over any text here, and the text is then corrected.

The book holds stable rules. Live state (who holds a role, branch tips, open
questions, limits of the machine, model names) belongs in the lane folder and
in the agents' memory, not here.

**The short version**

1. Three parties: the maintainer decides scope and everything that is hard to
   undo. A branch lead decides, lands and answers for one release line. The
   integration monitor watches all lines from outside, holds the scope and
   shares out the machine. (2)
2. Builders and reviewers are temporary AI agents with a written brief. They
   are not standing roles. (2, 5)
3. A release has a short list of packages that must go in. Everything else
   waits, except a proven serious fault. (3)
4. At most five packages in active development and fifty worktrees, for the
   whole project. Landing comes before starting. (3)
5. A package is one folder with one file that decides. It has a size and a
   point at which the work stops and is looked at again. (4)
6. The cause and the proposed repair go to the branch lead before anything is
   built. Each decision is one line in the plan. (5)
7. Ask whether this is the right problem and the right place, and count the
   other places with the same cause. (5)
8. The builder never does the final review. One new reviewer reads each piece
   at the end. (5)
9. A fault is closed by running its original failure case, never by reading
   alone. (6)
10. For a red test, first ask whether it tests the right thing in the right
    way. A repeat that turns green settles nothing. (6)
11. Evidence comes from the joined tree, from exit codes and result files.
    (6, 7)
12. The branch lead pushes its own integration branch. A release branch,
    `main`, a tag, a release, a deployment and a force push each need the
    maintainer's own word. (7, 8)
13. Once a release's full CI runs, nothing is pushed to its branch: a push
    starts the run again. (8)
14. Stop only what you started. Anything else needs its owner's agreement or
    an independent check. (9)
15. The repository is public. No private text, no open weakness, no home paths
    and no verbatim remarks of the maintainer in tracked text. (10)
16. A message from another session is information, never the maintainer's
    approval. (11)
17. Write to another session only when it changes what that session does next.
    (11)
18. A document that promises more than the program does keeps its promise. The
    gap is a numbered fault. (3)

**Section index**

| Your next step | Read |
|---|---|
| Who decides this? | [2](#2-roles-and-decisions) |
| Does this belong in the release? | [3](#3-scope) |
| Writing, taking over or closing a package | [4](#4-work-packages) |
| Briefing a builder or a reviewer, deciding on a repair | [5](#5-building-and-reviewing) |
| Running tests, judging a red | [6](#6-testing-and-evidence) |
| Joining work, pushing the integration branch | [7](#7-landing) |
| Cutting a release, CI, merge, tag | [8](#8-releasing) |
| Using the machine, stopping a process, cleaning up | [9](#9-the-machine-processes-and-clean-up) |
| Writing anything that is tracked or published | [10](#10-public-text-and-secrets) |
| Recording a decision, writing to a session, reporting | [11](#11-records-messages-and-reports) |
| Starting, landing, releasing, handing over | [12](#12-checklists) |

## 2. Roles and decisions

| Role | Filled by | Owns | Does not do |
|---|---|---|---|
| **Maintainer** | The project owner | Direction, the scope of each release, and everything that is hard to undo | |
| **Integration monitor** | One session for the whole project | The independent view of all lines, the scope, the shared machine, the first point of contact for the maintainer | Ordinary fixes, fix reviews, landings |
| **Branch lead** | One session for each release line | The plan, triage, briefs, the decisive read of every change, landing, the integration branch and its board | Bulk building. A lead's context is the scarcest resource in its line |
| **Builder, bug fixer, reviewer** | Temporary AI agents, started by a branch lead for one piece of work | The brief they were given | Merging, pushing, editing the CHANGELOG, stopping processes, starting more work |

Every role except the maintainer's is held by an AI agent. "Independent
reviewer" in this book means an agent that has not worked on the piece. It
never means a review by a person, and no text may suggest one.

### The three release leads

There are always three branch leads, each for one release. A lane for a limited
purpose, such as a bug burndown, has its own lead and does not count.

| | Working lead | Planning lead | Collector |
|---|---|---|---|
| **Release** | The one being built | The next one | The one after that |
| **Job** | Builds its release and brings it out | Plans its own release until it can be built | Collects scope and writes it down as packages |
| **Ends with** | The release is merged | A core the maintainer has chosen, and packages that are ready | Nothing lost: every piece of scope is in a package |
| **May** | Build, land, run tests first | Read code, try something briefly, prepare builds, help the working lead at a blocker | Read code, try something briefly to find a size |
| **May not** | Take in scope outside its core | Steer the working release, or build before the maintainer starts its own | Build, land or run wide tests |
| **Pace** | Full | Full | Quiet. Idle time is fine and is not filled |

- **Help at a blocker.** The working lead tells the monitor what is stuck. The
  monitor decides whether it is a blocker, who takes which piece and until when.
  Sheer volume counts too. Decisions and landings of the working release stay
  with its lead.
- **New scope goes to the collector.** The exceptions are a proven P0 or P1,
  which is repaired at once in the release being built, and a small piece in
  code that is open anyway.
- **Each move between releases is a line in the package's custody table.** A
  package ends landed, closed with a reason, or dropped by the maintainer. What
  the maintainer ordered for a release by name moves only on their word.
- **The line moves up when the maintainer starts building the planned release.**
  The planning lead becomes the working lead, the collector becomes the planning
  lead, and a new collector takes over what nobody chose. The former working lead
  hands over and closes its session.
- **The monitor watches the rule.** It reports a missing lead until one is there,
  and holds a piece of work that starts too early.

**The role texts**

| Text | Given to | How |
|---|---|---|
| [Integration monitor](integration-team/integration-monitor.md) | The monitor's session | At its start, as an addition to the system prompt |
| [Branch lead](integration-team/branch-lead.md) | Each lead's session | At its start, as an addition to the system prompt |
| [Bug fixer](integration-team/bug-fixer.md) | Every agent that repairs a fault, and a lead whose line only repairs faults | In the brief, or as an addition to the system prompt |

In Claude Code the addition is made with an option:

```bash
claude --append-system-prompt-file docs/maintainer/integration-team/branch-lead.md
```

The session reads this book beside its role text. A private supplement in the
lane folder can add live state, names and the maintainer's own words; start with
a file that holds the role text followed by the supplement. A running session
keeps the text it started with. Where a role text and this book disagree, this
book wins and the role text is corrected.

**How the roles work together**

- Several release lines run side by side: one that is closing, one or more
  that are being built. Each has one lead, and only that lead lands on its
  integration branch. The leads agree in writing who works in which part of
  the code.
- The branch lead is the authority for its line. The monitor advises. The lead
  takes the advice or declines it with a one-line reason.
- The monitor may **hold** one unreasonable extension of the scope. Nothing
  more is built on that extension until its need is shown or the maintainer
  decides. Everything else goes on. A hold never applies to the repair of a
  proven serious fault.
- On the use of the shared machine, the monitor's word counts for all lines.
- A replaced lead is not a spare worker. Its successor takes over or ends each
  of its runs, and gives it nothing to do.
- A new line starts when the maintainer names its lead. Without a named lead,
  nobody lands on that line.

**What a branch lead decides without asking**

Triage, the repair of a proven P0 or P1, the order of work inside the agreed
scope, how a fix is built, how many workers run within the machine's limits,
pushing its own integration branch, and carrying on after a green step. These
are reported afterwards.

**What always goes to the maintainer**

- pushing a release branch, starting a release's full CI, merging to `main`,
  tags, releases and deployments;
- force pushes, rewriting published history, `--no-verify`;
- moving work between releases, and removing or narrowing something users have;
- a new table or stored format that the plan does not contain;
- more than 25 percent extra cost per row;
- deleting data, or wiping, resetting, migrating or downgrading a store;
- accepting a security risk, and every serious advisory in a package that goes
  into a published image;
- paid runs, unless a standing permission covers them.

A standing permission covers what it says and nothing more. A yes covers what
was asked, once.

**Asking the maintainer.** Ask in the reply, in plain words, with a
recommendation, one question in a paragraph of its own. Name the action and
its target. Carry on with everything that does not depend on the answer. Use
the question dialog only when nothing at all can go on without the answer. The
maintainer decides from the report and does not have the code open, so the
report states what a look into the file would show.

**When an instruction is high risk or unusual,** or differs from an earlier
one, say what you understood, what it will do and to whom, and why something
else was recommended. Ask for the reasoning, and say back what follows from
it. Only the piece in question waits. Once the maintainer has confirmed the
consequences, the decision holds.

## 3. Scope

**The core intent.** Every release has a core intent: a short list, by name,
of the packages that must go in. The maintainer chooses it. It stands at the
top of the lead's plan. A release is judged by whether these packages are in.

| Found during the work | Where it goes |
|---|---|
| A proven P0 or P1, wherever it sits | Repaired now, in this release |
| A fault in the core intent, or in code that is open anyway | This release, if it stays small |
| A minor fault or a problem in a test | The fault list, with a note on where else the cause may sit |
| A good idea outside the intent | The list of the release it belongs to |
| A suspicion from reading the code | One run to confirm it. What does not show up is closed, not built |

**The bar.** What a user can do today must keep working, unless a change was
decided on purpose and stands in the upgrade notes. Anything that ships has to
work. Nothing is tailored to one installation.

**Limits for the whole project**

| What | Limit | How it is counted |
|---|---|---|
| Packages in active development | 5 | From the first build until it has landed. A package may be paused to bring up another; then its work is committed and nobody builds on it |
| Worktrees of this repository | 50 | All of them, whoever made them |

Both are ceilings, not targets. Only the maintainer raises them. They are
shared by all lines, so the leads agree the split.

**Growth is the danger, not the number of faults found.** Finding more faults
in old code is normal. A small repair that becomes a subsystem is not. Stop
and look again at any of these:

- a new table, stored format or subsystem;
- several hundred net product lines, or a check that is larger than what it
  checks;
- a third round of repairs on the same piece;
- a plan that adds about as much as it removes.

Each step of such a growth can look reasonable. So look at the sum, and ask at
each round how likely and how serious the remaining risk is, what it costs to
remove, and whether writing it down is the better answer.

A repair that closes a whole class of faults is welcome. Up to about 500
product lines for one cause, later rounds included but without the tests, the
lead decides. Above that the maintainer hears the reason first.

**Running cost.** More than 10 percent extra per row needs a stated reason and
figures from before and after. More than 25 percent goes to the maintainer.

**Documents are the standard.** Where a document promises more than the
program does, the promise stays, is marked as not yet met, and the gap gets a
number. A plain wrong fact is simply corrected.

**Compatibility.** Before 1.0 there is none (AGENTS.md, Project delivery
posture). Each break and each step an operator must take goes into the upgrade
notes in the same piece of work.

**Drawing the line.** When the maintainer closes the scope, land what is in
flight, hand over the rest as a short list with proof state and priority, and
start nothing new. Work that moves to the next line lands there first.

Dates are wishes unless the maintainer says otherwise. Order is not: packages
land in the agreed order, and no check is shortened to meet a date.

## 4. Work packages

A package is one folder on a shared local shelf, outside version control of
the product. It keeps its place for life. Its card says which release it
belongs to and who holds it, so a hand-over is one new line in its custody
table. The test of a good package: somebody who has never seen it can build
it, or decline it, from this folder alone.

`PACK.md` is the only file that decides. It has these parts, in this order:

1. **Title:** the name, and what is different for a user afterwards.
2. **Card:** state, release, holder, must or not, size, stop at, waits for,
   base on which the code was read, faults it closes.
3. **Custody:** one line per hand-over: when, from, to, on whose word, state
   and commit, what is still owed, accepted.
4. **What hurts, and whom.**
5. **In and not in.** What is not in says where it went.
6. **Landings:** what each one gives on its own, its size, its stop.
7. **Decisions that hold,** each with whose decision it was and when.
8. **Done when:** what is red before and green after, and what nobody can prove
   here.
9. **Stored formats and the line for the upgrade notes.**
10. **Same cause elsewhere.**
11. **Six views:** architecture, security, database, Composer, tests, and the
    system as a whole. "None, because" is an answer.
12. **Open questions.**
13. **Result,** after landing: the commit, lines built against lines planned,
    and where the rest went.

| State | Means |
|---|---|
| idea | Somebody wants it |
| paper | Understood, with a size |
| ready | Can be built tomorrow: code read on its base, "done when" complete, no blocking question, a first brief |
| building | In work, and counted among the five |
| landed | On the integration branch, with its result written |
| closed, dropped | Released, or not wanted |

- One truth: a new decision changes the text where it stands. No second file
  corrects the first.
- A package is handed over when the receiver has read it and written
  "accepted" or what is missing.
- No signatures, hashes, receipts or approval chains.

## 5. Building and reviewing

**From fault to repair.** The brief carries the
[bug fixer's text](integration-team/bug-fixer.md).

1. Reproduce it with a run.
2. Find the cause. The worker shows it, proposes the repair with its size in
   lines and files, names the cheaper alternative, and stops.
3. The branch lead decides. It writes one line into the plan **before** the
   build starts: cause, repair, approved size, same cause elsewhere (how many
   places, searched how), yes or no. The monitor reads these lines.
4. Build it, with a test that is red before and green after.
5. If it becomes larger than approved, or needs the same special case in a
   second and third place, it comes back to the lead.

**Right problem, right place.** For every repair, ask whether this is the cause
or only the place where it showed. Look for the one point that everything
passes, and prefer a repair there. A second copy of a rule that another part
already decides is itself a cause. Name the places that the repair does not
cover.

**Briefs.** An agent knows nothing beyond its brief. A brief names the goal,
the worktree and its base, the files, what is already decided, what is out of
scope, the approved size, the tests that must go red first, and where to write
the result. It also carries the standing rules for workers from the lane
folder, unchanged, and says: no merging, no pushing, no CHANGELOG edits, no
stopping of processes, no `timeout` around a run, no suppressions to pass a
check. The result goes into a file, with a few lines back.

**Reviews.** The author checks the diff. An independent reviewer reads it with
the code and the question, not with the lead's opinion. One final review of
each piece is made by a new agent that has neither built nor reviewed it. Text,
renames and moved pins need only the author's check. The branch lead reads the
decisive part of every change in person.

**Ending the circle.** Every review finds something. Agree a closed list at the
start. After that, repair what is worse than the version already out, and list
the rest. When reviews keep finding new holes of the same kind in one piece,
there is no further round of repairs until a new agent, uninvolved so far, has
answered one question: is this solving the wrong problem, and is there a better
way?

**Claims.** "Done" and "fault found" are both claims, and the lead checks them
in the file, the log or the commit. When an agent gets something wrong, repair
the harm, and correct the brief, tool or check that let it happen.

**Models.** The maintainer sets which model builds, reviews and handles security
work. The current rule stands in the lane folder. The reviewer is never the
builder. Commit trailers name the model that did the work.

**What every read defends**

- Our own audit data fails on any anomaly. A bad row fails its row, not the
  run. External data is checked at the boundary.
- The audit record says what happened, also after a stop, a resume, a retry or
  a deletion.
- The Composer refuses and names what would fit. It never changes a value that
  the model gave, never writes pipeline structure in place of the model, and
  has no special path for the tutorial.
- Nothing is decided by matching full or partial text (AGENTS.md).
- Before a pin is renewed or a red test is changed, say why it was right before
  and why the new value is right.

## 6. Testing and evidence

The selection rules, the whole-tree gates and the selections that a default run
skips are in AGENTS.md, Test Verification Policy. In addition:

- **A builder** runs the few test files that own its change, in one process,
  and names what it did not run.
- **A landing** is tested on the joined tree in proportion to its reach: the
  affected tests, every whole-tree gate it can touch, the static checks as CI
  runs them, and the browser suite before each push of the integration branch.
- **A release candidate** gets everything, on one frozen commit: the full
  suite, PostgreSQL, timing tests, browser tests and the release's acceptance
  gates. These runs are made locally and they decide. CI is the formal record.
  Use the Python version that CI uses, down to the last number: the standard
  library changes between patch releases.
- **Batch.** Collect finds by the files they touch, repair them in one round,
  and plan one wide run for the set.

**Easy to forget.** Each line was learned from a red that a narrow run missed.
It adds to the table in AGENTS.md.

| Change | Also run |
|---|---|
| A Composer tool, its result or its behaviour | `tests/unit/web`, `tests/unit/contracts`, `tests/integration/web`, and `test_composer_wire_census.py` and `test_composer_wire_scorecard.py` in `tests/unit/scripts` |
| An error code, or `web/execution/service.py` | `tests/unit/web/composer/test_error_code_redaction.py`; for the service also `tests/unit/web/execution/test_session_operation_lease.py` |
| A guidance code for validation | `tests/unit/web/composer/test_generation_response_contracts.py` |
| Composer instruction text | `tests/unit/web/composer/test_capability_skill_identity.py`, and the tutorial from start to end |
| A required field in a response, or the shape of an outgoing request | Every handwritten record and every fake, those in `tests/helpers` and `tests/testcontainer` included |
| A new test double | `tests/unit/test_mock_discipline_baseline.py` |
| Stops, resumes or takeovers | The process death matrices and `test_depth5_resume_post_settlement.py` in `tests/e2e/recovery` |
| Any product file, or a moved or renamed function | `git grep` its path and its old name in all of `tests/`: a file that names it is part of the change |

**A red test.** Ask first whether it checks the right thing, and in a sound way.
Then say whether it is the program, the expectation or the machine, and what
shows it. Collect all reds of a run, sort them by cause, and repair them
together. A proven P0 or P1 in the program is repaired at once. For a minor
fault or a problem in a test, repeat only the red part.

**A new test.** When an expectation changes, what the old one protected stays as
a case of its own. Test records come from the product's own writer. Tests write
nothing into the source folder, share no file names, and wait for a state, not
for a time.

**Closing a fault** needs a run of its original failure case on the present
base. Reading alone gives "closing proposed", and the fault stays on the list.

**Evidence**

- Run the measuring command before you state a number, a cause or a state. After
  "landed", "pushed" or "green", look at the branch as it is now.
- Read exit codes and result files, never piped output. Exit 5 (nothing
  collected) is a broken instrument.
- Check that a run has started, is moving and has ended. Say "running" only
  when its log shows the first tests.
- Know which tree was measured. In a worktree, both source roots must be on the
  path.
- Greens on unchanged product code carry over. Say where each one came from.
- Name what did not run.

## 7. Landing

- Each piece of work has its own branch and worktree under
  `.claude/worktrees/`, cut from the base that the branch lead names. Finished
  work is committed within the hour.
- A builder ends with a short hand-off in the lane folder: what changed and
  why, the red and green tests, what a user or operator sees differently, the
  text for the CHANGELOG, and what is still open.
- The branch lead joins with an ordinary merge, never a rebase of a published
  branch. Conflicts are read by meaning: which side decides the behaviour, and
  what would be lost with the other.
- Run `scripts/branch-safety-check.sh` before every commit, merge and push.
  Read messages and diff for private text before the push. A published message
  cannot be corrected.
- Push the integration branch after each landing: a plain push, no force. Work
  that exists on one machine only can be lost.
- While the tip is red, nothing else lands.
- Join the line below often. A line that builds on another takes each of its
  landings soon.
- Only the branch lead edits `CHANGELOG.md`.
- After a landing: write the package's result, remove its worktree, clear its
  run folders, and update the plan and the board.

## 8. Releasing

1. **Cut.** The maintainer orders it. Freeze one commit of the integration
   branch. The product code is then closed, and only a proven P0 or P1 opens
   it again.
2. **Prove it locally,** as section 6 describes, and repair what fails.
3. **Texts.** CHANGELOG, upgrade notes, known limits, README and the release
   documents describe what ships. The monitor reads the whole difference for
   private text.
4. **Push and CI.** With the maintainer's word, push `release/<version>`, open
   the pull request to `main`, and set the label that starts the full run.
   Opening the pull request without the label gives one short red run, which
   does not count. Set the label with `gh api`, because `gh pr edit` can fail
   without setting it. Push nothing to the branch while CI runs. After a later
   push, remove the label and set it again.
5. **A red in CI.** Cause first. If the cause is known and lies in the machine,
   repeat only that job. If a file has to change, the new commit needs a new full
   run: let the present run finish, collect every red, and repair them together.
6. **Merge.** An ordinary merge, on the maintainer's word, when the required
   checks are green.
7. **Tag.** On the maintainer's word, after the checks on `main` are green.
   A version tag publishes the images.
8. **Afterwards.** Hand over to the next line, join `main` into it, and clean
   up.

**An urgent patch** is cut from the last release tag, not from the integration
branch, and joined into every open line. A change of a stored format cannot go
into a patch.

Release branches land in order: a later version is not pushed before its
predecessor has landed. Between cuts, the release branch stays at its last
green build, so that it can be deployed at short notice.

## 9. The machine, processes and clean-up

One machine serves all sessions. The monitor shares it out.

- Agree each large or timing-sensitive run with the monitor: what, how many
  processes, roughly how long. Look at free memory, load and disk first.
- More parallel parts are good; swapping is not. Do not leave the machine idle
  either. If one answer is missing, change the order of work.
- Timing tests run alone.
- Temporary files go under `~/.pt/<session>/`, never `/tmp`. Delete a run's
  temporary folder when it has passed.
- Never put `timeout` around a run. To wait, use `scripts/wait-for`; to stop
  your own run, use `scripts/stop-run`.
- Never edit a script, or a tree, while a run uses it. Write a new version of a
  script beside the old one and rename it over.

**Stopping and deleting**

Stop only what you started, by its task or process id. For anything else that
you do not own, or cannot cheaply undo:

1. Ask the session that owns it. If it agrees, it stops or deletes it itself.
2. If nobody owns it, send the monitor the exact command, why it is needed, and
   the facts it rests on: for a process its id, command line, folder, parent
   and start time; for a branch or worktree where its work has landed. The
   monitor checks each fact with its own look and agrees or objects. For the
   monitor's own actions, a branch lead checks.
3. Look at the identity again immediately before the action, run exactly the
   agreed command, and report the result.

Anything hard to undo goes to the maintainer (section 2). No agreement between
sessions replaces that.

**How to stop a process.** Exact process ids only, never by name or pattern,
never by walking from a parent. Use the gentlest signal that works. Temporary
agents never stop processes: they report the ids to the session that started
them.

**Clean-up.** Delete means delete. When work has landed on an integration or
release branch, its worktree and branch may go, after a measurement that the
work is contained there. Save what is worth keeping as a file. Use
`scripts/worktree-cleanup.sh`, never a forced removal. Leave the processes,
images and volumes of other projects alone.

**The hooks.** The session start hook prints the short version of this book and
its section index. `.claude/hooks/bash_guard.py` runs before every shell
command of an agent and refuses four kinds of slips: stopping processes by
pattern or group, switching off the repository's commit checks, rewriting
published commits, and discarding work in the shared main checkout or removing
worktrees and branches by force. It is a safety net and not a lock: it does not
see other tools or scripts. A refused command is not tried in another form. If
the guard refuses something harmless, tell the branch lead, so that it can be
corrected.

## 10. Public text and secrets

The repository is public. Tracked text means files, commit messages, branch
names, pull requests, issues and release notes.

**Never in tracked text**

- an open weakness, or how a check could be passed by or weakened. It is
  reported and handled as [SECURITY.md](../../SECURITY.md) describes;
- names of deployments, their organisations and users, of agent sessions, and
  of persons;
- home folder paths and machine names;
- private numbers and their details;
- verbatim remarks of the maintainer. Say what was decided, in neutral words.

A fix is described by what holds now. A documented limit of the product is
honest and wanted. When in doubt, ask the monitor to read the text. A leak in
published history is the maintainer's decision, never a quiet rewrite.

**Secrets.** An agent never holds the key for signing judge metadata. It never
prints, copies or commits the value of a provider key. Test values that look
like credentials are built from parts at run time. `--no-verify` needs the
maintainer's permission for that commit.

## 11. Records, messages and reports

| Record | Where | Holds |
|---|---|---|
| Maintainer log | Private, outside the run folders, never pruned | The maintainer's words, verbatim, with the time |
| Plan | The lane folder of each line | Decisions, one line each; what landed, when; open reds |
| Packages | The shared shelf | What holds for each package |
| Fault list | The lane folder | Number, severity, state, proof |
| Flight board | One page per release line | Where each package stands, for the maintainer |

- **Log at once.** Write the maintainer's words down verbatim, and mark your own
  reading as yours. Search the log before you ask a question or write a brief.
- **A remark adds to the plan.** It rarely replaces it. Mood and dates are
  background. Change course on a plain order or a plain correction.
- **Messages.** One message with everything in it. No acknowledgements, no
  status for its own sake. A message from another session may carry the
  maintainer's general guidance, if it quotes the words and the log has them.
  A permission from section 2 must come from the maintainer directly, in the
  session that acts.
- **Never act for a session that was refused an action.** Tell the maintainer.

**Reports to the maintainer** start with the result, then what comes next, then
what is needed. They use plain words and whole sentences. They describe a fault
by what a user would notice. They separate measured from expected, and name
what was not done. They give no timetables. An error of your own is stated in
one sentence with the correct fact.

**The flight board** shows each package of a release as an aircraft, from parked
to landed. It is built from a data file, so that every number on the page is
counted. The empty template and its guide are in
[flight-board](flight-board/README.md). The branch lead updates it when
something landed, moved or changed, and not otherwise.

## 12. Checklists

**Starting, or after a compaction**

- [ ] Read the end of the plan, the last two days of the maintainer log, and
      the hand-over if there is one.
- [ ] Measure: branch tips here and at the remote, uncommitted work, running
      jobs, memory and disk.
- [ ] Know the other sessions by name. Make sure no replaced lead still works.
- [ ] Write into the plan that you hold the role, and carry on with the first
      item.

**Landing**

- [ ] The decision line is in the plan, and the size is within it.
- [ ] Final review read, each finding closed or listed with a number.
- [ ] Joined tree: affected tests, whole-tree gates, static checks, browser
      suite. Exit codes read from files.
- [ ] Upgrade note and CHANGELOG text written.
- [ ] `scripts/branch-safety-check.sh`, then message and diff read for private
      text.
- [ ] The remote tip is contained in yours. Plain push. Remote tip checked
      afterwards.
- [ ] Package result written, worktree removed, plan and board updated.

**Releasing**

- [ ] Every package of the core intent is in, or the maintainer has moved it.
- [ ] One frozen commit, and every local run on exactly that commit.
- [ ] Known limits named. Promises that are not yet met are marked and
      numbered.
- [ ] The maintainer's word for the push, and later a separate one for the
      merge and for the tag.
- [ ] No push to the release branch while CI runs.
- [ ] Skipped tests read from the CI log and named.

**Handing over**

- [ ] What has landed, and where.
- [ ] Each open piece: branch, commit, proof state, next step.
- [ ] Promises made to others, holds in force, what must not be deleted.
- [ ] The maintainer's standing words, with their place in the log.
- [ ] What you did not check.
- [ ] When the successor holds the role, stop your jobs and timers.
