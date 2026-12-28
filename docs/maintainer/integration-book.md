# How we run integration

This book describes how the maintainer's own agent sessions run integration.
Outside contributors need only [AGENTS.md](../../AGENTS.md) and
[CONTRIBUTING.md](../../CONTRIBUTING.md).

A new agent reads it before it touches a lane, a landing or the shared
machine. It collects the rules that govern integration work on ELSPETH and
states each one as it stands now.

Updated through 2026-12-19. Earlier rules that have been replaced are left out.
Where an agent might still follow an old rule, a one-line "this replaced X"
note says so.

## 1. How to use this book

**Read order for a new agent**

[I 2026-12-19] Every role, the lead included, reads this book by section,
not end to end. At session start, on resume and after compaction, read the
short version and the section index below (the maintainer-local session
hook prints both), then, before each step, the section that step needs.

1. The short version and the section index below.
2. Before each step, the section of this book, and of
   [AGENTS.md](../../AGENTS.md), that the step needs. AGENTS.md is the
   covenant for every agent.
3. [CONTRIBUTING.md § Whole-tree gates](../../CONTRIBUTING.md#whole-tree-gates-and-conventions-you-will-hit),
   before you write code.
4. The header of a canonical script before you first use it:
   `scripts/worktree-cleanup.sh`, `scripts/branch-safety-check.sh`,
   `scripts/full-suite-gate.sh`, `scripts/examples-gate.sh`.
5. When you fan out lanes: section 5, "How lanes run".
6. The shared agent memory, starting at its index. Memory holds the live state
   this book leaves out.

**What lives here and what stays in memory**

| Here (stable rules) | In memory or private lane files (live or private) |
|---|---|
| How roles, rulings, scope, landing, tests, the shared machine, processes, models and public text work | Who holds each role today, by listed session name |
| Checklists | Current release state, branch tips, open queues |
| Rules, stated generically | Operational and environment facts |
| | Anything section 10 keeps out of tracked text |
| | Product rulings about composer behaviour |
| | Lock file locations; box numbers (they live in the runner's config) |

**Principles**

These seven principles shape every rule below. When a rule seems to conflict
with one of them, tell the lead integrator.

1. **The newest ruling wins.** When this book, AGENTS.md, a skill or memory
   disagree, the newest first-hand ruling wins. The lead integrator resolves
   the conflict and fixes the losing text. Where the run's current-rulings
   file and the book differ, the newer ruling governs, but an [I] never
   overrides an [M]: ask the lead.
2. **Tools over bans.** A recurring agent failure is answered by a tool or a
   standard construct that makes it impossible. A ban stays only until its
   tool ships, and it names that tool.
3. **Evidence once.** Each check runs once per landing, at the place that can
   see the most: the lead integrator's landing gates on the merged tree.
   Lanes send red on base (bug fixes and behaviour changes only) and their
   scoped tests.
4. **Reviews scaled to risk.** Review what could plausibly hold an error,
   scoped to that risk. Product code and any gate that blocks work or changes
   state (both as section 9 defines them) always get a final review from the
   other vendor, kept light for a mechanical diff; when only one vendor is in
   use, from a separate agent that neither built nor first-reviewed the
   change, and the evidence says the review was one-vendor. Other
   non-mechanical changes get a risk-scaled review by someone other than the
   author, which may be the lead's landing review. Other mechanical changes
   (pin moves, renames, dead code, docs) get the author's diff check only.
5. **Justify and concur.** Routine destructive work on something you do not
   own or cannot cheaply undo needs a stated case and an independent
   concurrence, in full, never shortened (section 8).
6. **Read what the step needs.** No whole-document reads beyond what the
   step needs, this book included ([I 2026-12-19]; see "Read order" above).
7. **Remove tool friction; keep and sharpen designed friction.** [M
   2026-12-19] Judge every piece of friction by one ordering: security,
   reliability and accuracy, then efficiency, then speed. Remove tool
   friction, brittleness and overhead (tools that fail on small
   irregularities, cost tokens to drive, need hand-holding or produce noise)
   and routine traffic that checks nothing. Keep designed friction, such as
   the second agent's reason check, independent review and roles set against
   each other, and sharpen it by cutting the bad friction out of it, for
   example what costs with no benefit, what buys a benefit at an unreasonable
   risk, and any control that costs more than the risk it retires. A proposal
   that would cut designed friction says so and goes to the lead; the default
   answer is keep.

**Glossary**

- **Box:** the one shared machine (section 7). **Custody holder:** the
  integrator who sets the box's limits.
- **Lane:** one unit of work on its own branch and worktree, with a lane
  folder under `.claude/lanes/`. **Lead:** on its own, the lead integrator; the session that owns a lane is always written 'lane lead'.
- **HANDOFF:** the file a lane gives the integrator to land it.
  **Handover:** the document one integrator or lane lead gives its successor.
- **Integration branch / candidate:** where the integrator stacks landed
  lanes for a release. **Release branch:** `release/**`, the branch a release
  PR comes from.
- **Red on base:** a new test fails on the base tree and passes on the lane.
- **Scoped set:** the tests a lane runs instead of the full suite.
  **Landing gates:** the checks the lead integrator runs once per landing on
  the merged tree. **Full gate:** `scripts/full-suite-gate.sh` on a frozen
  tree.
- **Runner:** the custody holder's `run.sh`, the only way lanes run tests; its
  config file `run.conf` holds the box limits.
- **Justify and concur:** a stated case for a destructive command plus an
  independent concurrence (section 8).
- **Pin:** a test that asserts code equals a recorded value.
- **Basetemp:** pytest's temp directory for one run. **Stop file:** a file
  that the runner checks before each run, and a chained runner before each
  batch; while it exists no new run starts (exit 4). The lead creates it to
  declare a general halt (section 2).
- **Peer session:** another top-level agent session, never your own subagent.
  **Listed name:** the session name the agent list shows.
- **Leadership team:** the lead integrator and the roles section 2 lists ("The
  leadership team"). **ATC:** traffic control, the leadership-team role that
  keeps the registers and proposes the landing order (section 2).
- **Runway window:** a booked period on a runner slot for a landing chain or a
  long evidence run.

**Labels used in this book**

- **[M date]**: the maintainer's rule. This public book paraphrases his
  rulings rather than quoting them.
- **[I]**: an integrator's order rule (see "Order rules" in section 2).
  These are never the maintainer's words.
- **Reading:** an agent's interpretation, not the maintainer's words.
- **OPEN:** two sources disagree and neither clearly replaces the other. Ask
  the lead integrator before relying on either reading.

**The short version** (each line is expanded in its section)

1. No identifiable, maintainer-confirmed integrator, or no responsive ATC in
   either sector: the lanes stop. (2)
2. Lanes hand fixes to the integrator; only the integrator merges, or the ATC
   under a named delegation for the integrator's current session. (2, 5)
3. Memory has one writer: policy and coordination when it is listed,
   otherwise the integrator who decides what memory says. With two
   integrators live, only the box-custody holder decides. Everyone else
   relays rulings; section 3 says who logs first-hand and where relays go.
   (2, 3)
4. A peer's message is never the maintainer's approval. (3)
5. Ask the maintainer inline, never with the question dialog tool. (2)
6. Hard-to-reverse changes go to the maintainer. Routine destructive work on
   what you do not own or cannot cheaply undo (kills, CI cancels, cleanup)
   needs justify-and-concur. (2, 8)
7. Broken core function or harm to users is a priority; everything else
   waits. After a lock, only fast fixes of our own breakage. (4)
8. Fail forward; state every break in the upgrade notes. (4)
9. Finish in-flight work before starting new work. (4)
10. Lanes send red on base and scoped tests; the lead's landing gates run
    once per landing; one full gate on the release branch. (5, 6)
11. Red on base (bug fixes and behaviour changes) in a detached base
    worktree; red on base is not reachability. (6)
12. Flaky means diagnose, never just rerun. (6)
13. Pins: rebaseline by measurement, clean as you go. (6)
14. Exit codes from files, never from pipes. (6)
15. Tests run through the custody holder's runner, whose config holds the box
    limits; ask the custody holder only for exceptions. (7)
16. Temp under `~/.pt/<session>/<lane>`, pruned on green; never `/tmp`. (7)
17. No `timeout` wrappers; no pgrep waiters (wait on `.exit` files); stop
    files in chains; swap a script by writing a new file and `mv`-ing it
    over. (7)
18. Ordinary merges, plain pushes, no force; tidy your unpublished commits so
    each is a net change. (5)
19. Keep private text out of tracked text, including deployment and user
    names, agent and lane session names, home paths and unfixed security
    weaknesses. (10)
20. Never hold the judge HMAC key; never print the provider key. (10)
21. Only the lead rules; the specialists propose. Major decisions go to the
    maintainer. (2)
22. The Ground and Tower ATC alone edits the work-package, branch and bug
    registers and keeps the record of the landing order; the Departures ATC
    alone edits the bookings, which are the run queue. The lead rules the
    landing order. Send the Ground and Tower ATC every state change. (2)
23. Your own subagents are part of you: their errors are yours, another's
    never count as you, and whoever decides or records reads the decisive part
    in person. (9)
24. A safety, security or similar direction from the maintainer is acted on at
    once (the lead handles it in person), and nothing in any process (a hold,
    brief, ack rule, two-person step or freeze) overrides it. Otherwise, where
    his words could mean a drastic, hard-to-reverse action or a gentler one,
    take the gentler, reversible reading (a halt is graceful by default); take
    the drastic one only when his words say it unambiguously ("stop everything
    now"), and in between the lead uses judgement or asks him one question.
    (2, 3)

**Section index** (read the section your next step needs)

| Your next step | Read |
|---|---|
| Starting or resuming a lane | [§12](#12-checklists) "Starting or resuming a lane"; [§5](#5-landing) "How lanes run", "From lane to integrator" |
| Running tests, waiting on a run, using the box | [§6](#6-testing) "Scope"; [§7](#7-the-box) "The coordinator owns the runner", "Runners and waits" |
| Proving a fix (red on base, flakes, pins) | [§6](#6-testing) "Red on base, done right", "Flaky means diagnose", "Pins" |
| Handing off a lane | [§5](#5-landing) "What a HANDOFF carries"; [§12](#12-checklists) "Handing off a lane" |
| Landing or pushing (integrator) | [§5](#5-landing) "Reviewing a HANDOFF", "Merging into the integration branch", "Pushing"; [§12](#12-checklists) |
| Killing, cancelling, deleting or cleaning up | [§8](#8-processes-and-ci) "Justify and concur", "How to kill a process" |
| Briefing a subagent or Codex, or reviewing | [§9](#9-subagents-and-models) |
| Writing tracked text, commit messages, secrets | [§10](#10-public-text-and-security) |
| Scope, freeze, lock, compatibility, CHANGELOG | [§4](#4-releases-and-scope) |
| Asking the maintainer, recording a ruling | [§2](#2-roles-and-authority) "How to ask him"; [§3](#3-rulings-and-records) |
| Deciding who decides, or what goes to the maintainer | [§2](#2-roles-and-authority) "The leadership team" |
| Reporting a branch, a new sha, READY or a bug | [§2](#2-roles-and-authority) "The ATC (flow and traffic)" |
| Composer guidance, the tutorial | [§11](#11-composer-invariants-and-the-tutorial) |
| Releasing, or taking over as integrator | [§5](#5-landing) "Merging a release to main"; [§12](#12-checklists) |

## 2. Roles and authority

| Role | How it is filled | Owns | Never does |
|---|---|---|---|
| Maintainer | The project owner | Base rules, scope, release placement, anything hard to reverse | — |
| Integrator | Appointed by the maintainer, or handed over by another agent with his confirmation | Landing, the release branch, the landing queue, the CHANGELOG section, and box custody if it is the custody holder. With two integrators live, only the box-custody holder decides what memory says (see sections 2 and 3). | Lands work it has not checked |
| Lane lead | A session given a scope | Delivering that scope; deconflicting with peers; handing each fix to the integrator | Merges into integration branches or main |
| Builder | A subagent or Codex run briefed by a lane lead or the lead integrator | Implementing a brief | Commits (Codex), merges, edits the CHANGELOG, kills processes, writes memory, edits its runner |
| Review subagent | A subagent, read-only. If it can write, the diff is hashed before and after, and a changed hash voids the review (section 9) | An independent review written to a file | Edits the tree it reviews |
| ATC (traffic control) | Stood up by the maintainer or the lead at the start of an integration; answers to the lead integrator | The registers (packages, branches, bugs), the proposed landing order, measured overlaps and edges, runway windows, alerts | Rules; builds, or runs suites other than the landing gates of a merge delegated to it; edits memory; asks the maintainer directly; merges, pushes or deletes branches unless the lead has delegated that named action for the current session |
| Architect | Stood up by the maintainer; answers to the lead integrator | Investigation (deep dives, spikes, policy questions); shape checks of designs and briefs; keeping the architecture docs and this book consistent with the rulings (it proposes the edits) | Rules; directs lanes or dispatches builders; merges or pushes; edits memory, product code or tracked files; gives the final review of a shape it advised on |
| Policy and coordination | Stood up by the maintainer when a release needs it; optional on a light integration | The ledger, open items, decision and question registers, current-rulings file, check-in register, status files and handovers. Writing memory as set out in sections 2 and 3. Drafting tracked guidance for the lead to land. Appending the maintainer's direct messages and relays to the verbatim log, marked by source. Drafting the records part of the daily consolidation, chasing what is waiting and preparing the lead's decisions. | Rules; interprets (a change of meaning is a Reading for the architect and the lead); builds or dispatches builders; edits the ATC's work-package, branch or bug registers; edits or removes an existing verbatim-log entry; merges or pushes; executes a cleanup without justify-and-concur |
| Integration tooling specialist | Stood up by the maintainer; answers to the lead integrator | The integration tooling (scripts, registers' tooling, gates, the landing scheduler, the runner config): watching its use, proposing improvements, pushing back on tooling that has not earned its place, proving and staging what the lead approves | Rules; directs lanes; merges or pushes; edits memory; builds a tool the lead has not approved; edits an installed script in place |

**The leadership team**

[M 2026-12-14] On a large integration the lead integrator works with a
leadership team, so that one session is not spread across the whole
delivery. The team is:

- the **lead integrator**, the integration and strategic lead ("The
  integrator", below; `lead-integrator.md`);
- **traffic control, Ground and Tower**: the registers, the proposed landing
  order, collisions and the line after each landing (`atc.md`);
- **traffic control, Departures**: test slots, run starts and run results
  (`atc-departures.md`);
- [I 2026-12-19] the **reviewer**: the team's independent second session. It
  reviews, concurs, checks reasons and drafts, scans tracked diffs for private
  text and runs the monitoring sweep, lane liveness included, from outside
  the roles it watches (`reviewer.md`). It holds no ATC sector: a lost ATC is
  relieved by a new session the lead launches. It audits the steward's
  quality sign-offs before landing: every P0 and P1 package in full, and an
  unannounced random sample of the rest, at a rate the lead sets from the
  escapes recorded against sign-offs;
- [I 2026-12-19] the **steward**: the lanes' tactical decisions under a named
  delegation from the lead, in a written and exhaustive class. [M 2026-12-19]
  It owns the lanes' quality: it reviews each lane's evidence from its files,
  never running the tests itself, and signs off before a READY goes to the
  ATCs. It puts quality ahead of speed as friction, not a roadblock, taking a
  judgement call to the lead within one check-in. It brings the lead finished
  branches through the ATCs (`steward.md`). Whether it is essential is in the
  current-rulings file; while it is missing, its decisions and the lanes'
  READYs fall back to the lead;
- the **architect**: technical and policy investigation and shape checks
  (`architect.md`);
- **policy and coordination**: the records, the pen for memory and the
  derived guidance, and the lead's executive support
  (`policy-and-coordination.md`);
- the **integration tooling specialist**: the integration tooling
  (`tooling-specialist.md`).

The role files are in `docs/maintainer/integration-team/`.

- **Instantiation.** [M 2026-12-14] The maintainer stands up each role as its
  own session, started with that role's addendum from
  `docs/maintainer/integration-team/` appended to its system prompt. The
  addendum is the role's working brief; where it and this book disagree, the
  book wins and the addendum is fixed [I] (an addendum is not a ruling; if it
  carries a newer first-hand ruling, principle 1 applies and the book is
  updated).
- **Only the lead rules.** [M 2026-12-14] The specialists work for the lead
  and propose; only the lead's word is a ruling, and major decisions go to
  the maintainer with the lead's recommendation. A lane builds only on the
  lead's ruling, never on a specialist's proposal. Silence is never a
  ruling: no objection window, default or deadline turns a proposal into
  one. The specialists may relay the lead's rulings word for word and ask
  lanes for facts; they give lanes no orders. [M 2026-12-14] The specialists
  do not stop the lead from doing the work: where the lead needs clarity, it
  looks at the ground truth itself.
- **Context is the asset.** [M 2026-12-19] The lead's context is the most
  valuable asset in the process. The lead delegates almost everything except
  its own delegated actions (rulings, landings, pushes, the maintainer's
  channel, starting and stopping sessions) to a peer, a lane or its own
  subagents. Reading: the lead's look at the ground truth is reading what a
  decision rests on and its controls, not re-running the measurement. It runs
  a command itself only for an irreversible action it performs, at the moment
  it performs it. A ruling request to the lead carries its evidence already
  measured: path, hash and controls.
- **Support roles.** [M 2026-12-19] The other leadership roles follow the same
  principle to a lesser degree. They use subagents and lanes proactively for
  bulk reading, sweeps, drafting and measurement, and keep their own context
  for their role's judgements. This is not "never do it yourself": a small
  check that takes a few calls, the role runs itself. Delegation is one hop: a
  role's subagent does its work itself and never re-delegates, and no role
  hands its own duty to another role to save context.
- **When a delegate errs.** [M 2026-12-19] Taking the work back and doing it
  yourself defeats the reason it was delegated. Instead, repair the
  immediate harm, find the root cause (the brief, the role file, the tool,
  or the check that missed it) and fix that cause, so the delegate gets it
  right next time. The work stays delegated. [I 2026-12-19] This holds for
  every role over its own delegates: lanes, peers acting under its
  delegation, builders and its own subagents.
- **Two-man rule.** [M 2026-12-14] The architect proposes technical and
  policy changes, and the lead settles each with one of three answers: yes;
  yes after a panel review (an independent review by one or more agents with
  no part in the proposal, written to a file); or not yet, while the
  maintainer is asked whether he accepts the risk. Silence never
  approves. The architect does
  not set policy: it recommends from the maintainer's recorded words and
  names any gap.
  - Why: [M 2026-12-14] an old throwaway remark must not become, months
    later, a ruling nobody made, or a security hole.
  - Rule one [M 2026-12-14]: best practice is expected unless there is a good
    reason not to, and a proposal or ruling that departs from it names that
    reason.
- **Delegated actions.** [M 2026-12-14] The lead may delegate a named
  coordination action to traffic control for the lead's current session
  (for example, a merge it need not come back for). The lead sends each
  delegation, with its terms, to policy and coordination, which records it
  in the ledger. It lapses when that session ends (a compaction does not
  end it; a new session or a new lead does): nothing binds beyond one
  session, and the next lead starts with none. A
  delegated action is carried out under the same rules as the lead's own
  (for a merge: section 5 and the landing checklist in section 12, in the
  landing worktree the lead names), and the delegation names each step it
  covers: the HANDOFF review, the merge, the landing gates and the push.
  [I 2026-12-14] A delegation acts only while the lead who granted it is
  listed and responsive: no delegated action runs while command and control
  is stopped, and a delegation is suspended during the lead's absence.
- **Relaxing communication rules.** [M 2026-12-19] When a rule that only
  governs how the lead or other agents communicate (message form and size,
  acknowledgements, routing, target times, digests) gets in the way of
  delivering integration work, the lead may relax it without waiting for him,
  only as far as needed to restore good order. Each relaxation is a recorded
  ruling naming the rule, the impediment and how far it was relaxed, and he is
  told afterwards. It never reaches designed checks (the reason check,
  independent review, justify and concur) or the safety signals (STOP, the
  memory alert, a red, the stop when an essential role is missing). Where good
  order ends and designed friction begins will be refined over time.
- **Who talks to the maintainer.** [M 2026-12-14] The maintainer generally
  works only with the lead, unless something is fiddly or important. The
  maintainer may work directly with the architect to set policy on a heavily
  technical or policy issue, to save the lead's context. Otherwise the lead
  coordinates the team through its tooling: the registers, the landing
  scheduler where one exists, the decision and question registers and the
  ledger.
  - [M 2026-12-14] Follow section 3 for first-hand entries and relays. A relay
    carries the exact words, who said them to whom, the time from a date call
    and any proposed memory change. Send it to policy and coordination, or
    to the lead when policy and coordination is not listed. Policy and
    coordination appends the relay as relayed and tells the lead the line.
    The lead decides any ruling. The integrator who decides what memory says
    rules on any memory change. Policy and coordination records the ruling
    in the current-rulings file, closes the matching decision-register row
    with the citation and writes a memory change when it holds the pen.
    When policy and coordination is absent, the lead keeps the records.
    A change to a lane's work goes to the lead, which dispatches it.
  - [I 2026-12-14] A specialist's recommendation to the maintainer travels through the lead
    unchanged and attributed to the specialist, unless the maintainer is
    working with that specialist directly.
- **Decision levels.** [M 2026-12-14] Every decision has a level. When
  unsure, go one level up. Nothing here moves an item off "What always goes
  to the maintainer" (below).

  | Level | Who rules | Examples |
  |---|---|---|
  | Lead | The lead integrator, on the specialists' proposals: the architect on technical and policy questions, traffic control on order and collisions | Test shape, fixtures, naming, pin rebaselines by measurement, which instrument or control proves a claim, fix shapes before a build, cross-package design, scope splits, P0-P3 classification, reading a ruling by intent, a deviation from best practice, the landing order, anything that changes a landing's evidence bar |
  | Major | The maintainer, on the lead's recommendation (or the architect's, when the maintainer is working with it directly) | Composer invariants, schema, storage or upgrade breaks, security controls, release scope and ship or no-ship, merges to main, new ADRs and ADR amendments whose effect can no longer be delivered, changes to the maintainer's product, security, scope, compatibility or composer policy (the integration delivery process is the lead's own policy domain [M 2026-12-06]), compatibility exceptions |

- **When a release needs the full team.** [M 2026-12-14] Traffic control is a
  mandatory starter role: an integration starts with one, and the lanes do not
  work without one (see "Command and control", below). The architect is added
  when several lanes run at once, or when decisions open with the maintainer
  start to queue. [M 2026-12-19] A second ATC may be added; [I 2026-12-19]
  when one ATC is overloaded, two split the work by sector ("The ATC (flow and
  traffic)", below). [M 2026-12-14] Policy and coordination may be absent on a
  light integration; the lead then keeps the records and writes memory if it
  is the integrator who decides what memory says. [I 2026-12-14] When no
  architect is present, the lead makes the standing check and the
  contract-overlap call itself or sends them to an independent reviewer
  (section 9); neither is skipped.

**The integrator**

- **Appointment.** [M 2026-11-23] A valid integrator is one he has appointed,
  or one another agent handed the role to and he then confirmed.
  A peer naming itself does not count. Nor does a handover he has not
  confirmed.
- **No command and control, no work.** [M 2026-11-23] When an agent, or a
  group of them, cannot name an integrator he appointed, or one handed the
  role and then confirmed by him, the lanes stop: no lane does any more work.
  - Why: the integrator owns landing, the box and the caps. Work without
    custody is how branches get lost and the box gets overrun.
- **Command and control.** [M 2026-12-14] Lanes do not proceed without an
  active lead integrator and a responsive ATC. If either is unavailable, the
  lanes stop.
  - Why only the lanes: [M 2026-12-14] lanes are the ones that could do damage,
    by landing a branch without the integrator. The support roles (ATC,
    Architect, Policy and Coordination, Tooling) land nothing on their own
    authority: the ATC lands only under a named delegation, and no delegation
    runs during a stop (see "Delegated actions", above). So the leadership
    roles keep working.
  - During an absence: [I 2026-12-14] nobody rules. The lanes stop; the
    leadership roles carry on with their own tasks and records but make no
    rulings and give no orders until the lead is back or the maintainer
    appoints one.
  - Check-ins: [M 2026-12-14] every lane and leadership role registers on
    the run's check-in register what it is working on and when it will next
    check in, updates its own row at each step, and keeps the time it gave.
    [I 2026-12-19] The interval is 60 minutes for every role: its check-in
    cron and `.agents/integration/checkins.py set --file PATH --agent NAME
    --doing TEXT --every 60`. The 30-minute answer rule below is
    unchanged. A lane with no assigned work hibernates: it stops its check-in
    cron, writes STOOD DOWN (hibernating) on its row with the time and on
    whose word, keeps its context, and is not messaged until it is woken to
    be handed work.
    A role that will be away for longer than its interval, such as a paused
    lane, declares itself offline on its row with a reason and an end time
    at most 24 hours ahead (`.agents/integration/checkins.py set --file PATH
    --agent NAME --offline UNTIL --reason TEXT`). The overdue check skips
    the row until then and reports it overdue after. Its next check-in
    clears the declaration. The row is
    the liveness signal: nobody sends a status request to a row that is
    offline, stood down or not overdue. The reviewer's sweep and the lead's
    refresh sense overdue rows. For a lane, the reviewer first measures
    whether its work is live, then chases it once and reports to the lead
    and the Ground and Tower ATC; an overdue leadership row goes to the lead
    once (`reviewer.md`).
  - When: [I 2026-12-14] the lead or the ATC is unavailable when it is not
    listed by session name, or has not answered a message within 30 minutes.
    [I 2026-12-19] "Responsive", wherever this book uses it (delegations
    included), means not unavailable by this rule: a shorter hold is not
    absence. [I 2026-12-14] This 30-minute rule is for the lead and the ATC
    only; [M 2026-12-14] a paused or offline lane is never chased for a status
    report. A lane checks at every start, resume and compaction, and before
    each new step.
  - What a lane stops: new work, test runs, merges and pushes. It commits its
    own work locally as WIP, writes a RESUME note in its lane folder and sends
    the one stop message ("A missing essential function", below). [I
    2026-12-16] It leaves runs already in flight to finish, and never kills
    one to stop: with no lead, nothing is killed (section 8).
  - Loud, not silent: [M 2026-12-14] coordination roles must not just block.
    The lead or the ATC, whichever is still answering, tells the maintainer
    at once, naming the missing session, its last write and its listed
    state. When the ATC is the one missing, the lead also starts the
    recovery below.
  - Who lifts it: the missing session's return, or a replacement in its place:
    the lead recovers a lost ATC or starts a new one (see "Who starts or
    replaces an ATC"), and the maintainer appoints a replacement only for the
    lead. A peer or another support role cannot lift it.
  - Recovering the ATC is the lead's job. [M 2026-12-14] The lead, with the
    tooling specialist's help, tries to recover a lost ATC, or starts a new
    one; if that fails, it declares a general halt. Meanwhile the other
    leadership roles carry on with their own duties. In order:
    1. Recover: check the ATC's listed state and its last write, and message
       it.
    2. Replace: start a new ATC from the team README's launch line (if the
       lead can't launch it, the maintainer runs it), and hand over from the
       old ATC's log and the registers.
    3. General halt: put the stop file in the run's lane folder, so the
       runner refuses new runs (section 7), tell every session by listed
       name that all work stops, and tell the maintainer. This widens the
       lanes-only stop above: a general halt stops every session.
  - Lifting a general halt: [I 2026-12-14] the lead removes the stop file
    only once a responsive ATC is back, and tells every session by listed
    name; or the maintainer lifts it.
- **A missing essential function.** [M 2026-12-19] The lead decides which
  leadership functions are essential and records the set in the
  current-rulings file; only a ruling changes it. If an essential function is
  not listed or not answering, primary work stops: every lane stops and sends
  one message saying it has stopped and which function is missing, to the
  steward if there is one, otherwise to the lead, or to the maintainer when
  the lead is the one missing. It sends it once, with no repeats or pinging.
  Manager work does not stop: the lead tells every leadership role once that
  primary work has stopped, and why, since they may be needed for the
  clean-up. A missing function outside the set stops no lane; whoever notices
  reports it once to the lead. The lead keeps the team in good order: it
  recognises the fail state and recovers it, relaunching the role as a new
  session, or declares a general halt if recovery fails. It tells the maintainer
  at once that primary work has stopped [M 2026-12-14], tells the lanes when
  to resume, and reports the incident to him again after recovery or with the
  halt. With Departures lost, armed launches run until their caps unless the
  lead writes the runner STOP (as before). With both sectors lost, the lead
  relieves Ground and Tower as above, the lead stops run starts or launches a
  new Departures. The reviewer gives the formal peer reviews; when it cannot,
  the lead names another reviewer.
  With the lead lost (the 30-minute rule), Departures arms nothing new and
  holds its own waiters by their own STOP files, recording each for re-arming.
  It never writes the runner STOP.
- **Who starts or replaces an ATC.** [M 2026-12-14] [M 2026-12-19] The lead
  recovers a lost ATC or starts a new one, under the recovery steps in
  section 12. The maintainer appoints a replacement only for the lead.
- **Scope, roles and sessions.** [M 2026-12-19] He delegated scope to the
  lead, and the starting, stopping and restarting of ELSPETH Claude sessions.
  That includes standing up a new role with a toolkit from the tooling
  specialist. [I 2026-12-19] Stopping or restarting another role's session
  still needs justify-and-concur, or the formal peer review when work is in
  flight: the delegation removes asking him, not the second check.
- **The lead directs policy and workflow.** Each release's appointed lead
  integrator owns the delivery process, from scope to lanes to the integration
  branch to the release. It may add, change or remove arrangements there
  without asking, and lanes follow its directions and this book. Lanes take
  workflow questions to the lead, not to the maintainer. Moving scope between
  releases, configuration changes (including a guard or harness configuration
  change, which needs his first-hand yes; a relay is not enough [M
  2026-12-06]), security decisions and the hard-to-reverse actions below still
  go to him.
  - How: at every lane start or resume, and after every compaction and before
    each new step, identify your release's integrator by its listed session
    name. Name it in every brief. If you cannot identify it, start nothing,
    land nothing and launch no runs; tell the maintainer, and ask him to
    appoint or confirm one.
  - Reading: leave runs already in flight alone. With no lead, if a run in
    flight is doing harm, a lane reports it to the maintainer and kills
    nothing.
- **One integrator per release line.** While one release closes, the next one
  already has its own integrator. Route each question or HANDOFF to the
  integrator of the release it belongs to.
- **Box custody** is held by exactly one integrator at a time, even when two
  are live. Every session runs tests through the custody holder's runner,
  which takes the shared lock, and asks the custody holder only for
  exceptions (section 7). When the custody holder declares done, the
  maintainer confirms who takes custody next.
- **One memory writer.** [M 2026-12-14] Memory has one writer at a time.
  The lead decides what memory says. [I 2026-12-14] With two integrators
  live, only the box-custody holder decides what memory says. See section 3
  for who writes.
  Relays and record lookups go to policy and coordination, or to the lead
  when policy and coordination is not listed. History: [M 2026-11-23] the
  identified integrator was the sole memory editor. [M 2026-12-14] The
  maintainer let the lead delegate the pen to coordination. [I 2026-12-14]
  The lead made that standing: policy and coordination holds the pen
  whenever it is listed.
- **Order rules.** The integrator may add operating rules (core pinning,
  worker caps, locks, CI timing, stop files) without asking, and labels them
  as its own. Within the delivery process the lead integrator may also change
  or remove them. Rules outside it (security, hard-to-reverse actions,
  composer invariants, scope) change only with the maintainer. An added rule
  never adds back an approval step the maintainer removed. If it would block
  work he ruled may go ahead, his ruling wins.
- **No branch gets lost.** [M 2026-11-17] Do not let too much work back up.
  If half a dozen branches are waiting to land, slow the workers down or land
  several together. Work must never become isolated or lost because
  40 branches of fixes piled up and half of them were forgotten.
  - How: the ATC keeps, for the integrator, a live inventory of every
    unlanded branch and worktree, measured from git ("The ATC (flow and
    traffic)", below). Keep the queue near six. Every branch ends merged,
    handed to an owner, or abandoned by the lead integrator once it has
    verified semantically that the integration branch or main does the same
    or better (section 5, "Closing order"). Any doubt: keep it and surface it
    to the maintainer.
  - The ATC also keeps the file listing every HANDOFF received and its state
    (received, merged at a SHA, refused), and updates it on receipt. The
    integrator re-reads it on every resume. Why: seven finished branches once sat unmerged for three days
    because the queue lived only in one session's context.

**The ATC (flow and traffic)**

Traffic control (the ATC) keeps the live picture of every work package,
branch and bug, measures overlaps, proposes the landing order and reports
collisions; it rules nothing. It answers to the lead integrator, which
defines its boundaries [M 2026-12-14], and it is the main operator of the
landing scheduler (`.agents/integration/scheduler.py`) where one exists
[M 2026-12-14]. Its working brief is
`docs/maintainer/integration-team/atc.md`.

- **Why the role exists.** [M 2026-12-13] Track every branch from take-off, not from when it is about to land.
  Lose no branch, and let no branch cause a rebase nobody expected. [M 2026-12-14] Incoming packages arrive with
  deadlines and priorities that shift, and must be slotted into several landing windows in the right order, with
  discipline and forethought. The maintainer added the role because one lead holding strategy, landing and
  tracking together was spread too thin.
- **Sectors.** [M 2026-12-19] He approved a second ATC. [I 2026-12-19] The
  work is split by function:
  - **Ground and Tower** keeps the registers, the scheduler's edge, hold, ack
    and pin inputs, the trial merge and the line's integrity after each
    landing.
  - **Departures** keeps the bookings file, which is the live run queue, plus
    the results log, the GO files and their waiters, and its STATE file. It
    runs the scheduler and the stall check. In the runner config it adds and
    removes lanes and sets the slot order; the box limits there stay the
    lead's.
  - Every file has one writer, named in its header. A fact for another
    sector's file is sent, never written.
- **Handoffs are rows, not messages.** An item stays with its sender until the
  receiver's row exists, and the sender reads that row.
  - Departures books a run only from facts Ground recorded (READY, branch@sha,
    the selection file and its hash), and refuses a request without them,
    never measuring them itself.
  - Tower requests landing windows as bookings.
  - A lane sends its run request to Ground, which records the facts.
  - After its post-landing check, Tower tells Departures, which releases the
    bookings held behind that landing. Departures alone writes bookings.
  - Ground copies run results into the registers.
  - Before closing out a landed branch's worktrees, Ground reads Departures'
    STATE and skips any tree an armed waiter or queued run names.
- **Read-back.** Every booking and GO carries its branch@sha, slot, label and
  selection hash, and the requester checks them against its request.
- **Arming.** The waiter's call form, its process record and how a relief
  verifies or replaces a waiter are in the waiter script's header. The
  invariants:
  - One live waiter per GO path, and none armed when its GO path exists. A
    waiter is replaced only after it has been seen to exit on its own STOP
    file.
  - A trigger counts only if it is no older than the GO that started its
    predecessor, so a stale exit file never opens the gate.
  - Immediately before its GO, a waiter checks the runner STOP file and any
    box hold, and writes a held marker instead if either is present.
  - Each waiter has a cap; an expired one is re-armed with a fresh cap, and
    the sweep flags it EXPIRED, not stalled.
  - A used GO is removed once its exit is recorded.
- **Results.** A result is exit 0 or 1 only. Every other exit is void,
  recorded with its code, and never cited as red or green.
- **STATE files.** Each sector keeps a STATE file of live items only,
  rewritten atomically, with a freshness header (writer, write time, last log
  entry). Departures' STATE cites each waiter's arming record rather than
  copying it. An incoming controller reads STATE and the tail of its log,
  verifies every live line against ground truth, and only then acts. A STATE
  older than its log is rebuilt from ground truth.
- **Go-around.** Any refusal, hold, STOP or line move aborts cleanly to the
  last accepted state: a run is re-queued; a landing goes back to Tower with a
  re-measure owed; a trial merge on a moved line goes back to prep. It is
  reported, and never retried in a loop without a diagnosis.
- **Register checks.** The ATC runs the tracking and drift scripts after every
  register edit; both exit 0. The drift script is
  `.agents/integration/branch-drift.sh`.
- **Set tools.** Set-intersection tools run under the C locale.
- **Cleanup.** Cleanup during a run is done by the work's owner: a landed lane
  deletes its own disposable leftovers the same day [I 2026-12-17], or the ATC
  at close-out. Deleting worktrees and branches, your own included, is
  justify-and-concur (section 8). The ATC marks the rows from its own
  measurement and deletes only under a named delegation, which never replaces
  justify-and-concur for each deletion.
- **Tidies.** A tidy is accepted only after the tree equality is measured.
- **Drift.** A drift entry is either a fact to record or a defect to raise,
  never something to leave.
- **Handover.** A handover to another ATC goes like an integrator handover
  (section 12); the maintainer or the lead names the successor.

**What the ATC owns**

| It owns | What that means |
|---|---|
| The three registers | It is the **sole editor** of the work-package register, the branch register and the bug register in the run's lane folder. Lanes and the lead send it facts; nobody else edits these files. Why: three editors made the same table stale three different ways. |
| The landing order | One table in the branch register is the **single source** of the landing order. Every other file points to it and never restates it. The ATC proposes the order; the lead rules it; the ATC writes it down and keeps it current. [I 2026-12-19] A slip changes nothing in this table: items hold in order (section 8, "A slip: hold, don't replan"); a change comes only from a replan the lead rules, or a free change. |
| Measured constraints | File overlap between every pair of in-flight branches; each branch's overlap with what the line changed since its base; trial merges that predict conflicts; distance behind the line now, and after the landing in flight. |
| Ordering edges | Every must-land-before edge, with its **kind** and **source**. A *file* edge is measured. A *behaviour* edge (the branches share no files, but one fix must land first) is declared by the owning lane, the architect or the lead, together with its reason. |
| Runway windows | Which landing or long evidence run holds which runner slot, when it started, and when it is expected to end. Windows include non-landing occupancy, such as a lane's final suite on the landing slot. |
| External holds | Every wait on someone outside the lanes (most often the maintainer): what is asked, by whom, and when. The register shows what each hold blocks. |
| Alerts | A blocked critical path, a runway conflict, a surprise-rebase risk, a branch with no row, a row that git contradicts, a hold ageing. |

**What other roles do for it**

- **In:** [M 2026-12-19] lanes send the ATC and the steward their results and every state change, never
  the lead ("Results go to the steward and the ATC", section 5). A state change means a branch created or
  deleted, a new sha, a run starting or ending, a backup ref created, and a bug found. [I 2026-12-19] The ATC
  must record these, so they keep coming, batched into one message per sweep or beat. READY comes through the steward with its
  sign-off; [I 2026-12-19] Ground records READY only when the signed sha equals the branch tip, measured with
  git. The lead forwards rulings, landings and order
  changes. The lander reports each window's start and end.
- **Bug intake.** Every bug is still registered at once (section 5). The finder reports it to the ATC, which
  writes the row, gives it a package and keeps the counts. Priority stays with the lead; the architect may
  propose a priority or a package move through the lead. [I 2026-12-14] Lanes write each bug to an
  append-only intake file in the run's lane folder; the ATC drains each line into the bug register and marks it
  drained; the tracking script flags any line left undrained for more than 30 minutes.
- **Registered at creation.** A branch gets its row when it is created, not when it is ready (section 2, "No
  branch gets lost"). A branch with no package, no owner, no planned actions or no landing slot is an alert:
  the lead adopts it, or brings it to the maintainer.
- **Cadence.** [I 2026-12-14] The ATC owns the timed sweep, at least every 30 minutes while lanes are
  active and after every landing. A full sweep runs the tracking script and the drift script and re-measures
  overlaps.

**The architect (technical and policy)**

The architect investigates technical and policy questions, checks the shape
of designs and briefs, and keeps the architecture docs and this book
consistent with the rulings. It answers to the lead integrator, proposes and
never rules (the two-man rule, above). Its working brief is
`docs/maintainer/integration-team/architect.md`.

- **Before anything goes to the maintainer.** The architect finds his
  earlier words and quotes them with their date. Only words that answer that
  very question settle it; words said about something else are a gap, and
  the gap is named to the lead, which decides under the two-man rule whether
  it goes to him. It says whether the question is
  obvious (and why it still needs him), a policy choice inside a technical
  one, or genuinely open.
  - Why: questions already answered have been put to him again, and
    paraphrases have been relayed as rulings (section 3).
- **Standing check.** A change that touches the composer invariants (section
  11) or the trust-tier model gets the architect's read before it lands. A
  suspected breach goes to the lead; an exception goes only to the
  maintainer.
- **With traffic control.** Traffic control measures file overlap between
  branches. When an overlapping file defines a contract (a schema, a tool
  result, a stored shape, a public API), it sends the pair to the architect
  before it proposes the landing order. The architect classifies the overlap
  as a textual merge or a design conflict and advises the lead, and traffic
  control books what the lead rules. Pure textual overlap goes straight to the
  proposed order. Ordering edges that come from behaviour rather than shared
  files are named by the owning lane, the architect or the lead, with the
  reason; traffic control records every edge with its kind and source. The
  architect proposes bug priorities and package moves through the lead;
  traffic control applies the lead's word.
- **Mechanical changes.** Mechanical changes get no architect check
  (principle 4). For other changes it says whether an ADR or an ADR
  amendment is needed.
- **Spikes on the box.** A spike that runs on the box goes through the
  custody holder's runner, in a window traffic control books.
- **Its advice is not a ruling.** An architect recommendation cited as a
  ruling is the permission laundering section 3 forbids.

**Policy and coordination**

Policy and coordination is the lead's records manager, executive assistant
and keeper of the derived guidance: it keeps the ledger, open items, the
decision and question registers, the current-rulings file, the check-in
register, status files and handovers, chases what is waiting and prepares the
lead's decisions. [M 2026-12-14] It writes the current-rulings file on the
lead's decision, checks the text against its sources and reports the path and
line. It does the same for memory when it holds the single memory pen
(sections 2 and 3). It drafts edits to the role files and this book for the
lead to land. It answers to the lead integrator and does not build. It may be
absent on a light integration. The lead then keeps the records and writes
memory if it is the integrator who decides what memory says. Its working
brief is `docs/maintainer/integration-team/policy-and-coordination.md`.

- A maintainer quote with no entry in the verbatim log is flagged,
  never repeated as a ruling, whoever relays it.
- [M 2026-12-14] Memory files are kept current: each leads with the current
  rule, and a short History at the foot keeps only what is still needed to
  understand it. Historical detail is cut only where its source is in the
  verbatim log; a ruling older than the log stays in History, since memory may
  be its only copy. A store-wide rewrite follows section 3 ("Independent
  verification for rewrites").
- [M 2026-12-14] Where technical questions and policy overlap, policy and
  coordination checks the architect's Readings against the verbatim log and
  the records. The architect checks drafts from policy and coordination for
  meaning lost or changed. Neither settles a disagreement; send it to the
  lead with both positions and their sources.
- It records and reshapes but does not interpret: a reshaping that would
  change a rule's meaning is a Reading for the architect and the lead.

**The integration tooling specialist**

The integration tooling specialist keeps the integration tooling (scripts,
register tooling, gates, the landing scheduler, the runner config) fit for
purpose: it proposes improvements, smallest first, and pushes back on
tooling that has not earned its place. It answers to the lead integrator and
builds only what the lead approves, with implementation by Codex on sol or
Claude Opus subagents, whichever fits (section 9). Its working brief is
`docs/maintainer/integration-team/tooling-specialist.md`. The integration
tooling's own tests are run by the tooling specialist, and by the lead at
landing, directly with `pytest .agents/integration/tests -n 0`, logged to a
file and judged from the exit code. They are light and outside the ELSPETH
suite, and `run.sh` takes only `tests/`.

- A staged lane-folder tool is installed by the lead with `mv` (section 7);
  a tracked change goes through a lane branch and a HANDOFF like any other,
  on the checks section 5 gives tooling.

**Lane leads**

- [M 2026-11-17] Within the integrator's constraints, a lane lead is
  authorised and required to deliver its scope, deconflicting with other
  agents as required and relying on the integrator to land its work cleanly.
- [M 2026-11-18] Do not come to the maintainer. Work autonomously
  with the integrator as far as possible; he checks in periodically for hard
  blockers.
  Settle sequencing and coordination with the integrator. Keep a short
  blocker list ready for the maintainer's check-in.
- Hand each fix over on its own branch with a HANDOFF. Never merge into an
  integration branch or main yourself.

**What always goes to the maintainer**

- Hard-to-reverse changes: deleting data or volumes; discarding uncommitted
  work; deleting an unmerged published remote branch; wiping, resetting,
  migrating or downgrading a store; rewriting landed or pushed history or
  force-pushing; deleting unlanded product code that nothing supersedes;
  wiping shared state; merging to main (a Major decision, above). (Process
  kills, local CI cancels, end-of-work cleanup, and deleting or abandoning a
  local branch the lead integrator has verified semantically as superseded do
  not: see sections 5 and 8.)
- Moving scope between releases, and any serious finding before the merge (the
  integrator's Reading, section 4) or after a lock.
- `--no-verify` for a specific commit.
- Confirming a new integrator or a change of box custody.
- Rulings a plan reserves for him, and removing or narrowing a capability
  users have.
- Any decision on security risk.
- Raising CI runner count or CI parallelism.
- Any response to a model provider's safety filter other than the standing
  rule in section 9.

**How to ask him.** [M 2026-11-23] Ask him questions inline: the question tool
hard-blocks the session and stops integration. Put each question in
your reply with the options and a recommendation, keep working on everything
that does not depend on the answer, and treat his next message as the answer.
Never use the question dialog tool.

## 3. Rulings and records

- **Quote rulings verbatim.** Record the exact words, who said them to whom,
  and when. Mark your reading separately ("Reading: ..."). For a broad
  approval, such as a one-line go-ahead, record what it covers and which
  open questions it does not settle.
  - Why: paraphrases have been relayed as rulings and had to be withdrawn.
  - Where: [M 2026-11-24] exact words go only in private records (the
    integration ledger, memory and lane notes). Public tracked text,
    including this book, paraphrases them and keeps their dates.
- **The verbatim log and derived guidance.** [M 2026-12-14] The maintainer's
  exact words are kept in the private verbatim log. The derived guidance
  (the current-rulings file, memory, the role files and this book) draws on
  the verbatim log for his words and on the recorded sources for integrator
  orders and adopted Readings. Because the original language survives,
  broad policy is interpreted, fleshed out and aligned with established
  industry and engineering best practice and applicable government policy,
  except where that clashes with what he said. An extension an agent
  proposes is a 'Reading:' until the integrator adopts it. Then it is [I].
  The verbatim log
  settles any dispute. A specific ruling (one that names an item, a mechanism,
  a number or a date) is not extended: a gap in it is named and asked about
  (see "Ambiguity is asked, not resolved" below), as are destructive actions.
  Once a day consolidate the derived guidance toward cohesion and best
  practice. Policy and coordination starts it and drafts the records part
  (duplicates, fragments whose meaning the sources establish,
  contradictions, tracing each line to its source: the verbatim log for his
  words). The architect drafts the interpretive part (the gaps a ruling
  plainly left and the neighbouring policies its intent requires). Each
  checks the other's draft. The integrator approves what survives, policy
  and coordination writes it, and the integrator tells the maintainer what
  changed. [I 2026-12-14] When one of the two roles is absent, the lead does
  its part (one drafting subagent for the records part, or the Readings
  itself), with the advisor as the second check. When both are absent, the
  lead runs it with one drafting subagent and a second, independent checking
  agent; the same agent never drafts and checks.
- **The verbatim log is append-only.** [M 2026-12-14] It lives in its own
  private folder outside every run folder and survives release cleanup.
  Release cleanup never touches it. Entries are never edited, removed or
  pruned.
  Memory cuts history only where its source is in the log. The lead and
  policy and coordination each append what the maintainer types directly
  to them as first-hand. Only the lead logs what the maintainer types to
  the lead. Policy and coordination appends relayed words as relayed.
  - Why: guidance built from one-line rulings drifts and fragments; keeping
    the original words makes it safe to smooth the rest.
- **Ambiguity is asked, not resolved.** When a specific approval is ambiguous
  (for example, a general approval of additional scope that names no items),
  ask which items it covers. A run of the maintainer's remarks on one topic
  adds constraints to one design. A stated change of mind is acted on at once.
  An interjection that might be one (for example "hang on") gets one inline
  question first, and [I] no order on the topic goes out until he answers.
  Never ask what a recorded ruling already answers. Case 2026-12-19: a thread
  on acknowledgements. Do not act on an ambiguous remark. State your reading
  back to the maintainer and record his confirmation. Before taking an item to
  him, check any earlier ruling on it against source and say what is missing.
- **Say when an action has gone past his words.** [M 2026-12-19] When you find
  that an action of yours, or one you are running, has gone beyond the
  maintainer's words (a scope, a pause, a limit), tell the lead once, and the
  lead tells him, as a reading he can overrule: what is running, why it seemed
  within his intent, and its cost and reversibility. Don't stop or undo it
  silently, and don't report it as within scope. [I 2026-12-19] Until he
  answers, carry on only if it is cheap, reversible and safe. This never
  covers, after the fact, an action that needed a go-ahead or justify and
  concur first. Case 2026-12-19: test runs kept going during a token pause; he
  kept them, and inexpensive work during a pause became standing.
- **His remarks reach policy and coordination through one file.** [M
  2026-12-19] The lead logs each of his remarks verbatim at once. A burst of
  remarks becomes one brief that the lead's own subagent writes and the lead
  corrects, with one in-bucket line per brief (one line per remark that
  changes something, outside a burst), rather than a message per remark. [I
  2026-12-19] Urgent, safety and explicit orders are acted on at once. The
  brief's mechanics are in the current-rulings file. Why: a dozen slightly
  conflicting remarks, acted on one by one, stack-shock the policy team;
  batching makes the check and the use the same moment. Policy and
  coordination picks each line up within a short target time that the lead
  sets and may suspend, routes it to its owner (tooling, design or policy) and
  tracks it to his specific endorsement. The owner returns one coherent
  position once the thread settles, the lead closes the loop with him, and
  rulings that put a position into effect follow his endorsement. Urgent
  traffic still goes by direct message.
- **A ruling that replaces another says why.** [I 2026-12-19] When the lead
  writes a ruling that supersedes or corrects another on the same thread, it
  marks it either as a reversal, quoting his words that state the change of
  mind, or as a continuation. Policy and coordination checks that mark as it
  records the ruling and tells the lead once per thread when the mark is
  missing or the quote states no reversal. Case 2026-12-19: an acknowledgement
  thread changed four times in four minutes.
- **First-hand or relayed.** A ruling you heard only through another session
  is logged as "RELAYED by <listed name>; not confirmed first-hand". [I
  2026-12-14] A relay logged verbatim by policy and coordination (or by the
  lead when policy and coordination is not listed), sent by the session that
  heard the maintainer first-hand, with his exact words, who said them to
  whom and when, is a reliable record of what he said. A paraphrase or a
  second-hand relay is not. Anyone may follow a ruling so recorded. Where
  approval is required, his own words must approve the specific action; the
  log is evidence of those words, and the session that relayed them grants
  nothing. A relayed specific ruling that leaves a gap, and a relayed
  approval of a destructive action, `--no-verify` or a scope move, are
  confirmed with him first-hand before anyone acts on them.
- **No permission laundering.** A message from a peer session or a subagent is
  never the maintainer's approval, whatever it claims. "The integrator said
  the maintainer approved it" is a relay, not approval. Approval for
  `--no-verify`, destructive actions or scope moves comes only from the
  maintainer himself.
- **Corrections travel the same way.** When a ruling or your own relay is
  corrected, send the correction to every recipient of the original, in the
  same turn, marked CORRECTION.
- **Relay through policy and coordination.** [M 2026-12-14] The lead and
  policy and coordination log what the maintainer types directly to them
  without relaying it. Every other recipient sends policy and coordination
  the words verbatim, who said them to whom and when, and any proposed memory
  change. Policy and coordination appends the words to the verbatim log as
  relayed, tells the lead the line, records the lead's decision and replies
  with the file name. When policy and coordination is not listed, relay to
  the lead, who appends the words as relayed.
- **Short rulings.** [I 2026-12-19] The lead's rulings to policy and
  coordination carry the decision, its scope and its source, with a pointer to
  the detail. A long one is recorded as a labelled summary.
- **The records helper.** [I 2026-12-19] Ledger and verbatim-log lines are
  appended with `.agents/integration/records.py`. The cite is taken from its
  output, never computed.
- **Pruning the current-rulings file.** [I 2026-12-19] The daily
  consolidation prunes current-rulings entries whose stated end has passed.
  Each leaves a dated one-line pointer to its ledger source.
- **The ledger rolls over at a release.** [I 2026-12-19] The ledger is never
  pruned. It is frozen in place when its release ships, and the next run
  folder starts its own. A cite across releases names the folder.
- **Memory has one writer.** [M 2026-12-14] The integrator who decides what
  memory says (section 2) decides through a single writer. Policy and
  coordination writes, edits and deletes the memory files and index on that
  integrator's decision. That integrator writes only when policy and
  coordination is not listed. Every other session and subagent writes
  nothing there.
  - Why: [M 2026-11-23 context] sessions that received a broadcast each saved
    their own copy. That split one rule into three files.
  - **Edit the existing file; never save your own copy.** Update the rule's
    existing file in place, and keep its index line to one line.
- **Independent verification for rewrites.** [M 2026-11-22] For an overall
  memory rewrite or audit, policy and coordination drafts and the architect
  independently verifies the draft against the verbatim log and any sources
  for rulings that predate it. The lead approves the changes, and policy and
  coordination applies only the approved set. A single edit needs no second
  agent.
  - Why: [M 2026-11-22] an overall rewrite or audit is a root-and-branch
    change to memory, a no-lone zone; general changes to memory are not.
- **Label relayed figures.** [I 2026-11-19] "when you pass me a number from an
  agent's summary that you haven't checked against a file, say so in the same
  line." Every number carries one label: measured by me, measured by an agent
  (file named), computed, read, or unchecked summary. Say which view or
  configuration the instrument used. A lane's ETA is labelled as the lane's
  estimate.
- **Say what was not done.** [M 2026-12-19] A close-out, a sweep or a report
  others will build on ends with "NOT DONE:", naming each item not done or not
  checked. Write "none" only beside the list it was counted from. An
  unfinished step reported as unfinished is a correct report. Case 2026-12-19:
  a measured count found 4 worktrees with no note, which no report had named.
- **Address sessions by listed name.** [M 2026-11-22] Address a session by its
  name, not by its socket. Copy the exact name the agent list shows, never a
  socket path or a remembered address. [I 2026-12-19] Every session that
  messages the team, a helper included, is named at launch, and its check-in
  row carries the same exact name: an unnamed sender cannot be tracked as read
  or unread. Names change, so list again when unsure. After a crash, each
  session confirms its own identity and what it holds. Never infer lineage
  from a new name; ask the session. If two live copies of one session appear,
  the maintainer closes one, and runs that overlapped do not count as results.
- **Pull, not push.** [I 2026-12-19] The lead writes each ruling once, with
  its recipients, in its rulings log, and each role reads its own rows at its
  next wake; nobody relays a ruling by message. Send a message only when the
  recipient must act on it: an order to a lane, an answer that unblocks the
  asker, a STOP, a red, a memory or disk alert, a landing, or a state change
  the Ground and Tower ATC must record. Batch those into one message per
  sweep or beat. No copies for information only, and no reply that only
  acknowledges: acks go in the acks file.
- **Acks.** [I 2026-12-19] Between sessions only (asking or telling the
  maintainer is unchanged), ack in one line: an order that changes or stops
  your work; a stop, halt or memwatch alert, after stopping; a custody
  handover; a blocking question; a correction to what you acted on; or a
  message marked ACK NEEDED, restating its critical point. A register row is
  the ack for bookings and HANDOFFs (section 2); never send a bare ack, and
  always send a reply that carries new information.
- **Alarms reach Ground too.** [I 2026-12-19] A red on the line (a landing
  gate, the release-branch gate, CI on a pushed tip), a STOP, or a memory or
  disk alert goes at once to the lead and to Ground from whoever sees it,
  never to the lead only, so a lead on hold does not delay it. A red inside a
  lane's own review loop is not an alarm (section 5, "Results go to the
  steward and the ATC").
- **Instructions to builders go on disk too.** For a teammate that misses
  messages, write the instruction to a lane file it reads, numbered and
  time-stamped (for example `FROM-COORDINATOR.md`), and point the message at
  it. [M 2026-11-23] He preferred these lane files over new coordination
  infrastructure, because they had already solved the problem more cheaply.
- **Re-verify status before you write it** (AGENTS.md § Claims Must Be
  Measured), from the lane's latest report and logs, never a resume note.

## 4. Releases and scope

**Release lines**

- A closing release and the next one run side by side. Each has its own
  integrator and branch. [M 2026-11-22] Work does not stop: the next release
  starts immediately, but a line does eventually have to be drawn.
- The closing release gets a closing list set in advance, with its decision
  rules fixed before the runs. Nothing else blocks it.
- The next release's branch advances to the released tip by fast-forward or
  merge, never by rebasing pushed commits.
- Deferred scope is kept in a durable list for the next release, so that
  nothing pushed to a later release is lost. The planning paths under
  `docs/` (`docs/development/`, `docs/plans/`, `docs/design/` and others) are
  gitignored local maintainer files. The integrator keeps the list either in
  a local file that survives end-of-release lane cleanup, or at a tracked
  path that `git check-ignore -v <path>` shows is not ignored, and names it
  in the handover. Anything section 10 keeps out of tracked text stays in the
  local copy.
- Only the maintainer moves items between releases; whether to pull scope
  forward is his call.
- **0.8.18 priority: the engine.** [M 2026-11-24] The engine is a key
  priority: prove its correctness first, then optimise it. Engine breaking
  changes are open but not guaranteed. Correctness work lands before
  optimisation, and each engine breaking change is stated in the upgrade
  notes; the bar below still protects what users can do today. The item list
  is section N of the 0.8.18 scope document.
- **Peelable fixes.** An urgent fix is cut from the latest release tag, not
  from the integration branch, and merged into the integration branch in
  urgency order. If a patch release is needed, the same branches merge into a
  release branch off main; nothing is cherry-picked. A fix that changes
  stored shape (epoch, CHECK, schema) lands on the integration branch only
  and cannot be peeled.
  - Why: the integration branch carries refactors and process changes a
    patch must not, so its prefix is not a shippable patch.

**The bar (standing for every release)**

- [M 2026-11-21, locked 2026-11-23] Anything that amounts to core
  functionality being broken goes to the current release; he defers minor
  and non-core fixes to the next. The bar is now set and locked: it does not
  mean backwards compatibility, but it does mean that whatever works now has
  to keep working.
  - How: broken core function, or anything harmful or embarrassing a user
    sees, is a priority for the current release. Minor and non-core fixes wait
    for the next one.
  - No accidental regressions. Before landing, ask: does anything a user can
    do today stop working or get worse? If so and it was not a deliberate
    design decision, it is a defect to fix before landing. [M 2026-11-23]
    The bar plainly does not extend to deliberate design decisions. A
    deliberate change is stated in the HANDOFF and the upgrade notes.
  - Test what the user sees (for example, that card text renders), not only
    that a code path runs.
- **If it's in, it has to work.** [M 2026-11-20] Anything shipped has to work.
  Do not scope a fix to the easy formats or modes and leave a shipped one
  broken.
- **Never tailor the build to one installation.** [M 2026-11-21] Do not
  shape the build around how any particular installation is configured.
  Judge a change on its general merit.

**Freeze and lock**

| | Freeze | Lock |
|---|---|---|
| Source | [M 2026-11-21] Scope is now frozen: nothing new is added unless a show-stopper is found | [M 2026-11-23] No further changes are considered after the lock time; anything new found later is a fast fix for something the release's own work broke, or it goes to the next release |
| New features | No | No |
| Necessary fixes, broken core function, harm to users | Yes: [M] his direction to freeze is not guidance that blocks necessary changes; the patch has to work first and foremost | No, unless it is a fast fix of breakage this release caused |
| Pre-existing defect found now | By severity | Next release, even if serious; raise a serious one with the maintainer rather than slip it in. [I 2026-12-19] Exception: when the release's bar is no open P0-P2 at the main merge, a confirmed P0, P1 or P2 is fixed for that release, never deferred; a suspected one gets its red first, and is not deferred while it waits |

- **A fast hotfix** is a small, quick correction of breakage the release's own
  work caused. It is not a feature, and not a pre-existing defect found late.
- **The deferral bar.** [M 2026-11-22] Lean towards deferring, but reassess
  anything serious. Late findings default to the next release. [I 2026-12-19]
  The exception is a release whose bar is no open P0-P2 at the main merge:
  there a confirmed P0, P1 or P2 is fixed for that release, never deferred; a
  suspected one gets its red first, and is not deferred while it waits.
  Reading (the integrator's, not his words): serious means wrong results, an
  audit gap, data loss, or stuck or refused work. A serious finding goes to
  the maintainer before the merge. A fix may be built off the green candidate
  for evaluation; [M 2026-11-22] that is not yet a yes.
- **Bias to finishing.** [M 2026-11-21] Agents can still use their own
  judgement to surface scope or bring it in, but the general assumption is
  that the release should be put to bed. [M 2026-11-20] He would rather land
  what is needed first; if budget remains at the end, more can be considered.
- **Finish in flight before starting new.** [M 2026-11-15] Finishing work
  comes before failing fast, and being idle is no reason to start something
  new. Drive each in-flight lane to merged before you brief another.
  Why: wide work in progress delays every landing and once drove the shared
  machine into the kernel's out-of-memory killer.

**Fail forward and compatibility**

- **Fail forward.** [M 2026-11-22] The project fails forward. Do not revert or
  contort a fix to keep older in-flight runs or graphs working. State the
  break plainly in the upgrade notes: what refuses, and what the operator
  does.
- **Compatibility policy.** [M 2026-11-23] There is no backwards
  compatibility; that is the policy. There will be full backwards
  compatibility at 1.0. He may make a one-off variation for a specific need;
  that does not change the policy. Reading: before 1.0, write no migration
  code or compatibility shims for stores or records the current release
  refuses, and say in the release notes what stops carrying over. [I
  2026-12-14] A shape change either refuses the old store at the door (an
  epoch or format bump) or keeps the old shape readable. A release never opens
  a store it would then fail on (see "Corrupt stored data fails closed"
  below).
- **Pipeline YAML.** [M 2026-11-15] Of the extraction languages, YAML sits
  at the bottom level, and it alone must never break. [M 2026-11-16] A
  deliberate, documented plugin upgrade that refuses a YAML which ran with
  silently wrong behaviour is acceptable, with an upgrade note. [M
  2026-12-13] The special YAML line is lifted for now: a YAML change gets no
  different handling from other breaks under the 2026-11-23 policy, and is
  stated in the upgrade notes.
- AGENTS.md § Project delivery posture states the same policy, aligned on
  2026-11-23 at the maintainer's request. What still holds:
  - no migrations, resets, wipes or downgrades of any store without his
    approval;
  - preserve/refuse contracts stay as they are;
  - every break is stated in the upgrade notes;
  - nothing a user can do today breaks by accident.
  Ask the integrator whether a change needs compatibility work.
- **Epoch and CHECK changes go ahead when required.** [M 2026-11-23] They
  can go ahead if they are required; regular review processes apply.
  From 0.8.18, a change to the session schema epoch or to a database CHECK
  constraint needs no separate approval when the work requires it. The
  hand-off names it, the HANDOFF's reviewer checks it is needed, and the
  upgrade notes say that stores written by earlier releases are refused at
  startup and what
  an operator must do. Wiping, resetting, migrating or downgrading a store
  still needs the maintainer. Before 0.8.18 each such change needed his
  explicit approval.
- **Corrupt stored data fails closed.** [M 2026-11-22] Corrupted data is a
  bug, and the system should not proceed in a buggy state. [I 2026-12-14]
  Refuse an old shape at the earliest point that can tell: when the store is
  opened for a schema shape, when the record is loaded for a per-record
  shape (a typed refusal). Past that point a shape the current code does not
  write is corruption and fails closed. A store that is opened and then fails
  on a shape it admitted is a defect of the check at the door.

**CHANGELOG**

- Builders never edit `CHANGELOG.md`. Every HANDOFF ends with a CHANGELOG
  entry text block.
- The release integrator writes the release's section, normally in one
  commit, from those blocks. It checks that every merge is covered.
- CHANGELOG text for security fixes follows section 10.

## 5. Landing

**How lanes run**

- **One lane folder per run** under `.claude/lanes/<run>/` (gitignored), owned
  by the lead integrator; the runner in it belongs to the box custody holder
  (section 7). It holds the runner (`run.sh` and its `run.conf`), the
  current-rulings file, the ledger, the briefs, numbered instruction files for
  builders (section 3), each lane's `HANDOFF.md`, the three registers
  (ATC-edited), and `logs/` with every run's `.log` and `.exit` file. The
  landing scheduler and the drift script are not kept in the folder: they are
  tracked in `.agents/integration/` (see its README) and read the registers
  and the scheduler's data files from here.
- **The current-rulings file** is the one copy of the rulings in force for
  the run, labelled by kind. Every lane reads it on every start and resume;
  relays point at it instead of restating rulings. Superseded rulings are
  deleted from it, not struck through.
- **One branch and worktree per lane**, under `.claude/worktrees/<name>`, cut
  from the base the integrator names. Departures registers the worktree in
  `run.conf` (its box limits stay the custody holder's); the lane runs tests
  only through the runner (section 7) and never in another lane's worktree or
  the landing worktree.
- **Evidence is on disk.** Every run writes a `.log` and an `.exit` file.
  Lanes and the lead wait on `.exit` files (section 7, "Runners and waits")
  and judge a lane from git and those files, not from its own summary.
- **Results go to the steward and the ATC.** [M 2026-12-19] A lane sends its
  results, reds, greens and run outcomes to the steward and the Ground and
  Tower ATC, never to the lead, which does not track single packages: the
  leadership team does. [I 2026-12-19] Bookings go to Departures, and a
  question goes to the steward first. The lane's files are the record (the
  evidence, the HANDOFF, the result files); one batched message per beat to
  the steward and the ATC names what changed, because both must act on it.
  Status nobody must act on stays in the files. A red inside the lane's own
  review loop (red on base, a failing round) stays with the steward and the
  ATC; the steward brings it to the lead only when it changes a grade, the
  scope or a P0-P2 status. The steward brings the lead, as one consolidated
  item, only what is outside its delegated class (a P0-P2 grade, a ruling, a
  scope or policy question, a waiver). A lane writes to the lead directly
  only in a safety or security emergency, or when no steward is listed.
- **Bugs are registered at once.** Every bug a lane finds goes into the bug
  register, in scope or not, by writing each bug to an append-only intake
  file in the run's lane folder; the ATC drains each line into the bug
  register and marks it drained; the tracking script flags any line left
  undrained for more than 30 minutes. [I 2026-12-14]
- **A lane ends with a HANDOFF** (below). Only the lead integrator merges, or
  the ATC under a named delegation for the lead's current session (section 2).
- **Tooling and docs.** [M 2026-12-14] Agent tooling and integration docs are
  not product work: each still comes on its own branch with a register row
  and a HANDOFF, and the lead merges it on its own checks (its own tests,
  branch-safety, a private-text check of the added lines) in place of the
  landing gates and without a booked runway window, then tells the ATC the
  merge sha.
- **Proof depth follows risk.** [I 2026-12-14] A read-only report tool is
  proved by its controls (a known positive and a known negative) and by
  mutants on its verdict logic. It does not get repeated review rounds
  chasing edge cases nobody has met; an unmet case is recorded as a known
  limit. A gate that blocks work or changes state keeps the full depth.

**From lane to integrator**

1. Get the base commit from the integrator. Cut one branch per fix, in its
   own worktree under `.claude/worktrees/`, from that base. Tell the ATC
   when you create the branch, with its base sha.
2. Build, test (through the runner) and commit. Commit validated work at
   once: an uncommitted tree once held four finished fixes for three hours.
3. [M 2026-12-19] Declare READY on quality, never on a slot. Send READY only
   when the latest independent final review of the final tip (section 9) has
   no open P0-P2 finding and every P3 has a written disposition; if your last
   fix round changed non-mechanical code, have that diff reviewed again
   first. A window you can't make cleanly is missed, with no penalty, and
   nobody asks whether you can make one. Hand over with a `HANDOFF.md`
   (contents below), sending READY to the steward, which signs off on the
   evidence and takes it to the ATC; when no steward is listed, send it to
   the lead and copy the ATC. Never merge into the integration branch or
   main.
4. Prefer small, independent commits that each stand alone. Why: [M
   2026-12-06] the full-merge rule exists partly so that history can be
   bisected. Before handing off, tidy your own unpublished commits (squash,
   reorder) so each is a coherent net change that bisects. Record the tree
   hash before and after (`git rev-parse HEAD^{tree}`): they must match. Never
   rebase across a merge, and update any SHA you cited. The Bash guard allows
   `git commit --amend` only while HEAD is on no remote-tracking ref, so a
   published commit is never amended (section 8).
5. When the lead pauses a lane, stop its processes, commit its work locally
   as WIP on the lane branch (not pushed), record the SHAs and leave a RESUME
   file in the lane folder. Under a command-and-control stop (section 2),
   leave runs in flight to finish instead: with no lead, nothing is killed.

**What a HANDOFF carries**

Six items. The lead's landing gates cover the whole tree on the merge
("Merging into the integration branch"), so a HANDOFF does not repeat them.

1. **What changed and why.** Head SHA, base SHA, files touched. Include the
   composer guidance diff, or a statement that the change has no
   planner-facing effect (section 11); pins moved or touched, with before
   and after and whether each was kept, narrowed or deleted; any shortcut
   taken for speed; and the review-loop table: each round, its reviewer and
   vendor, its findings by grade, each closed or open, and the sha it
   reviewed, ending in a clean independent final review at the READY sha.
2. **Red on base**, when required (bug fixes and behaviour changes; section
   6): the named test ids and the log path.
3. **Scoped tests with exit codes**, the selection you actually ran, and the
   whole-tree gates it reached (or one line saying why none are reachable).
4. **Behaviour change and its upgrade-note line**: what a user or operator
   sees differently, and what stops carrying over; or "none".
5. **The CHANGELOG entry text block.**
6. **Open obligations and bugs found.** Operator obligations (allowlist
   entries needing re-signing, with the keyless trust-tier finding set
   compared with the base, not with zero; labels to apply); suites not run
   (testcontainer, timing-sensitive, Playwright, the tutorial); and every bug
   found, in scope or not.

**Reviewing a HANDOFF (the integrator)**

- **"Cleared" means scope only.** [M 2026-11-15] He meant that the scope was
  cleared; the work should still be quality-checked. Do not dispute a
  cleared scope, but still check quality.
- [I 2026-12-19] Check the steward's sign-off names the sha you merge and its
  evidence files. The steward has checked the evidence: red on base failing
  at an assertion, not at import; the scoped selection rebuilt and run on a
  tree containing the line tip as of the run's booking (later line moves are
  covered by the landing gates on the merged tree); controls; and the
  review-loop table. For a P0 or P1 package, or one drawn in the reviewer's
  sample, the reviewer's audit has also cleared it. With no steward listed,
  check these yourself. Either way, read the production diff in full and the
  decisive part in person.
- Check the decisive claims from the evidence (logs, a failing assertion, a
  surviving mutant). Do not re-review everything.
- A finding settled "for a stated scope" is open unless the lead ruled a
  split (section 9, "When review rounds converge").
- Check commit messages against section 10 before merging. A pushed message
  cannot be fixed afterwards.
- Hold a change for an independent review when its risk calls for one. It
  lands only after that review clears and its findings are ruled.
- The HANDOFF's reviewer works on a detached worktree at the handed-off SHA.
  The tree you merge must equal the tree that was reviewed.
- Your own reading of the code is not proof. Where a claim decides the
  landing, ask for an executed proof.
- "Accepted as code" is not "landed". A commit lands when a run on the merged
  tree covers it.
- Keep landing-order rules the lead states (for example, guidance text never
  lands before the code it describes).

**Merging into the integration branch**

- Run `scripts/branch-safety-check.sh` before every commit, rebase, merge and
  push, with the matching `--intent commit`, `--intent rebase`,
  `--intent merge` or `--intent push`, in the worktree you are acting in.
  Exit 1 means stop.
- `git merge --no-ff <sha>` with the message `merge <branch>: <summary>` and
  your session's trailers. Never rewrite landed or pushed history; merge
  forward.
- **Stack, then one gate.** [M 2026-11-19] Land all the code on the
  integration branch and land it from there; there are not the resources to
  run a full test suite for each individual fix. Unit tests and other
  relevant tests can still be run. Lanes land with scoped evidence. The
  integrator runs its landing gates once per landing on the merged tree, and
  one full gate on the stack.
- **The landing gates**, run by the lead integrator once per landing on the
  merged tree, own every whole-tree check:
  - the pytest files on the lead's landing-gates list (the architecture and
    whole-tree gate tests, including the mock-discipline baseline), through
    the runner;
  - `ruff check` and `ruff format --check` over the whole tree;
  - `mypy src`;
  - the pre-commit hooks at the merge commit, including the elspeth-lints
    changed-file rules.
  Before its HANDOFF a lane runs its scoped tests, the landing gates whose
  files are present, and the CI static steps as CI runs them (section 6); the
  landing gates run them again on the merged tree.
- **When the tip goes red, nothing else lands** until it is green. [I] If the
  landing gates on a merged tree fail, the lane is not landed: undo the
  local, unpushed merge (`git reset --keep <pre-merge-sha>`) and send the
  lane back for a fix round. [I 2026-12-14] Send the lane the gate's log path and a tally of
  the failures by error class; the lane diagnoses them.
- Evidence from a throwaway merge counts only after you have checked its HEAD
  and tree are what you think they are. Record which evidence ran on which
  tree, and what was not run.
- **Keep the landing tree clean.** Lanes run only in their own worktrees.
  Peers and test agents never run in or write into the integrator's landing
  worktree, so the integrator moves its tip without asking anyone. End-to-end
  configs and specs live in the lane folder. Read-only checks on a peer's
  tree use `git --no-optional-locks status`.

**Rebase hygiene**

- Right after a rebase, run ruff and mypy on the files both sides changed.
  The landing gates run them over the whole tree. Why: a textually clean
  rebase once dropped an import that newly landed code still used, failing
  eleven tests.
- Rebuild the scoped test list on the new tip and diff it against the old
  one. A count below the old base's count means the instrument is broken.
- Run the wide set after any rebase. Every recovered fix after one crash
  failed one to three newer pins on its first wide run.
- When a worker calls a failure "pre-existing on base", check which commit it
  used as the base.
- Use named two-dot ranges (AGENTS.md § Canonical scripts). Disable rerere for
  rebases (`git -c rerere.enabled=false`); it can replay another lane's
  resolution.
- After a crash, sweep every work branch with `git cherry <tip> <branch>`, and
  check behaviour, not commit subjects.

**Pushing**

- [M 2026-11-15] There is standing authority to push: every piece of ready
  code should leave the box for GitHub promptly. [M 2026-12-13] The integrator need not ask him
  before a push, but CI runs on this box: check memory and the run queue
  first. History: [M 2026-11-21] he meant only publishing the release branch
  itself; the work already done should not be lost.
- How: after each verified merge, push the candidate and release branches to
  origin. Plain push only: no force, no PR, not `main`, not another session's
  branch. Ask for anything else. This is stricter than AGENTS.md's leave to
  open draft PRs: lanes never open PRs, and the integrator opens release PRs.
- Run `scripts/branch-safety-check.sh --intent push` in the worktree being
  pushed. Never chain it to the push with `;`: a FAIL must stop the push.
- Pushes to `main`, `master`, and `RC*` start full CI. Release branches
  qualify through their pull requests to `main`.

**Merging a release to main**

- `main` requires a PR and passing required checks. For a same-repository
  `release/**` PR to `main`, add the `ci:run-release` label or mark the draft
  ready for review to run full CI, including Integration Tests.
- After pushing another release commit, remove and re-add `ci:run-release`
  to qualify the updated PR. An existing label does not trigger a new run.
  Wait for the required checks on the updated PR before merging.
- Merging to main, and tagging, happen only when the maintainer authorises it
  for that release ([M 2026-11-22] for example, his authorisation to get a
  release onto main at that point). Before the merge: the fixes have landed,
  a leak review of the whole release delta and a README and CHANGELOG
  review have run and their fixes are applied, CI is green on the PR head,
  and the tutorial gate is clean.
- **Ordinary merge; history that bisects.** Use a full merge. The project is
  partly an experiment in building software with AI agents, so its history
  should stay faithful where it can; and with engine,
  composer and plugin work landing concurrently, history has to support
  bisection. Faithful history is a preference, not a rule: a commit that only
  undoes or redoes the one before it records no decision and makes bisection
  harder. Before handing off, a lane squashes, reorders or rewrites its own
  unpublished commits so each one is a coherent net change (see "From lane to
  integrator"). Rewriting landed or pushed history and force-pushing still go
  to the maintainer (section 2).
  Auto-merge with the merge method works once checks pass.
- `gh pr edit` fails on PR bodies; use
  `gh api -X PATCH repos/<owner>/<repo>/pulls/<n>`.
- **Tags publish images.** A `v*` tag runs the image workflow as it exists at
  the tagged commit. That workflow refuses to publish unless main's required
  checks on the image SHA are green. So the tag goes on the merge that is the
  release, after main's post-merge CI is green and
  `scripts/cicd/check_release_required_checks.py` exits 0. Tags are annotated.
- The release CHANGELOG describes the behaviour of what shipped, not the
  intermediate defects fixed on the way, plus upgrade notes. Release-date
  edits are made at tag time.
- **Closing order.** [M 2026-11-22] Merge, then tag, then hygiene, then a full
  handover to the next integrator, then declare done to all peers.
  - Hygiene: [M] clean up worktrees and branches, make sure any Dependabot
    updates land, and do general hygiene. Use `scripts/worktree-cleanup.sh`.
    Land Dependabot through CI. Deleting worktrees and branches is
    justify-and-concur work (section 8).
  - What is kept: unlanded product code is kept, unless the lead integrator
    has verified semantically that the integration branch or main does the
    same thing or better; then the worse branch may be deleted. Any doubt:
    keep it and surface it to the maintainer. The default presumption for
    everything else is that once the code has merged to main it needs no
    further keeping, unless someone brings back a concrete reason. So old
    plans and old test results for code that has merged to main are deleted,
    not kept or surfaced. The same goes for proofs, probes, mutants and trial
    merges for that code.
  - Decide "merged" semantically, not only by git ancestry or `git diff`:
    code may have reached main by a cherry-pick or a rework. For a branch
    that git reports as unmerged, compare its changes with main's content.
    For each behaviour that is not in main, find out why: either it landed
    in another form, it was removed by design (cite the ruling), or it is
    unlanded and is kept. Record each superseded branch in a verdict file,
    one `branch<TAB>verified-by<TAB>evidence` line per branch. Preview with
    `scripts/worktree-cleanup.sh --superseded <file> --branch <name> --delete-branches`
    and add `--execute` for removal. You can also filter worktrees with
    `--path`. The script still keeps a listed tree that is dirty, in use,
    locked or holds ignored content beyond caches. An unmerged published
    remote branch still goes to the maintainer.
  - A tree whose only uncommitted content is byte-identical to files
    committed in main loses nothing on restore. Restore it, then remove it
    through `scripts/worktree-cleanup.sh --path <absolute-path> --execute`,
    never with a raw `--force`.

## 6. Testing

**Scope**

- **Scoped tests per lane; the full gate on the release branch.** [M
  2026-11-15] Before a merge, run only the subset of relevant tests; the full
  suite runs on the release branch once a batch of work has landed.
  [M 2026-11-22] Make sure lanes are not running the full test suite: they
  can run just the relevant tests, and then a full green run comes before
  the push.
- A scoped set follows AGENTS.md § Test Verification Policy (tests by reach,
  every whole-tree gate whose inputs could change), plus ruff and mypy on changed files; the CI
  static steps still run whole-tree, as CI runs them. State the selection and
  its exit codes in the HANDOFF.
- [I 2026-12-14] Before its HANDOFF a lane runs its scoped tests, the
  landing gates whose files are present, and the CI static steps as CI runs
  them (ruff, format, mypy and the rest). It does not run the full suite. The
  lead's landing gates (section 5) run again on the merged tree, which is
  the tree that can see the most.
- [I 2026-11-24] A branch that touches web worker or lifecycle code,
  `contracts/` or `core/` runs `test_web_landscape_mutation_fencing.py` and
  the fencing inventory before its HANDOFF. Those gates pin whole files by
  hash, so a locally green scoped run does not cover them.
- [I 2026-11-24] The integrator runs the whole `tests/unit/architecture`
  batch on the merged tree before every push of the integration branch, not
  only the gates the landed branches name.
- This does not relax AGENTS.md. A change whose effects scoped checks cannot
  bound (shared runtime behaviour, contracts, schemas, plugin registration,
  graph construction, test or scan infrastructure) still gets the full suite
  before it is merged for good. The lane says so in its HANDOFF and does not
  run the suite itself. The integrator schedules that run, normally as the
  stack's full gate on the local merge, before the stack is pushed. If it
  fails, the merge is undone (section 5).
- The full gate is `scripts/full-suite-gate.sh --execute` on a frozen tree.
  Its default stages are only `ruff,pytest`; pass `--stages` for the rest
  (mypy, contracts, lints, timing, and testcontainer, which runs serially).
  Read `summary.txt`; `frozen=NO` means the run is not evidence. The script
  defaults to 12 workers (8 with siblings): pass `--workers` within the
  runner's limits. Each run gets a directory under `--log-dir` (default
  `$ELSPETH_GATE_LOG_DIR` or `~/.pt/gates`, never `/tmp`) that also holds its
  `TMPDIR` and basetemp. Opt-in `--lock` and `--cores` flags take the
  runner's lock and core range.
  Run it with the harness's background-task support; use `--detach` only for
  a run that must outlive the session.
- The full-suite gate has no frontend stage. Before a release PR, run the
  frontend checks (unit tests, type check, lint, build) by hand on the final
  tip.
- A gate killed part-way through, or a preview gate, is not landing evidence.
- The pre-push set includes `tests/integration`, because CI's default
  selection does. When an integrator's "full run" lists its directories,
  check that it covers what CI's default selection covers.
- No full-suite rerun on an already-gated identical tree: AGENTS.md § Test
  Verification Policy.

**Add these by name** (each was learned from a red that a green scoped run
missed)

| Change | Also run |
|---|---|
| A new composer tool, a changed tool result, or changed tool behaviour | All of `tests/unit/web`, `tests/unit/contracts` and `tests/integration/web` |
| Any composer lane | `tests/unit/scripts/test_composer_wire_census.py` and `test_composer_wire_scorecard.py`; `tests/unit/web/composer/test_error_code_redaction.py` |
| A new validation guidance code or error code | `tests/unit/web/composer/test_generation_response_contracts.py`, and update its wire baseline fixture |
| Skill text | `tests/unit/web/composer/test_capability_skill_identity.py` |
| A changed outgoing request shape that tests fake | Every fake, including those in `tests/helpers` and `tests/testcontainer`; run the testcontainer test that uses it |
| Web sessions, composer protocol or the session service | `test_web_reserve_reviewed_contracts.py` and `test_session_db_mutation_authority.py` on the rebased head |
| A plugin source file | Refresh `source_file_hash` with `scripts/cicd/plugin_hash.py`; run `tests/unit/elspeth_lints/test_plugin_contract_rules.py`, the DAG scenario-corpus contract test and its production-path test |
| Schema, SQL, session or Landscape persistence, or a lock | `pytest tests/ -m testcontainer -n 0` |

- The full gate's lints stage is a non-blocking diagnostic. It does not gate
  the CI lint steps.
- A change to an authorised plugin's source hash also moves the web plugin
  policy hash, so web runs admitted under the old hash refuse to resume.
  That is acceptable when stated, never as a surprise.
- Before a release gate, the testcontainer and timing-sensitive selections may
  be run early, serially, on an export of the candidate, when the remaining
  items touch no schema, SQL or persistence.

**Red on base, done right**

- Required for bug fixes and behaviour changes only, not for refactors, pin
  moves or docs.
- Measure in a detached worktree at the base:
  `git worktree add --detach <path> <base>`, copy in only the new or changed
  test files, and run the named test ids with both of that worktree's source
  roots on the path. Check that `elspeth.__file__` and
  `elspeth_lints.__file__` resolve inside it (the runner does this check for
  every worktree in its config).
  Expect exit 1 with assertion failures. Exit 2 (failed to collect) is not
  red on base. Remove the worktree afterwards.
  - Why: reverting call sites while keeping new modules once made a test look
    red on base when it could not even import there.
  - Keep imports of new modules out of module scope in red/green test files.
- **Red on base is not reachability.** It proves the branch is wrong, not that
  a user can hit it. Before calling a finding critical or routing it to a
  release, prove reachability through the real entry point, or trace that the
  production caller can produce the triggering state. Until then, label it
  "reachability unproven".

**Flaky means diagnose**

- [M 2026-11-22] He wants a bit more effort put into flaky tests in this
  case, mindful that many of the flaky tests seen earlier were the real
  worker error that was later retired. Then: that one was a flaky test, but
  also a real system bug.
- How: never accept "passes at `-n 0`" or "passes on rerun" alone. Read the
  traceback, name the failure mode, and check it against known real defect
  classes (lease loss, worker death, eviction, deadline races, teardown leaks).
  Check the base commit, and whether the code under test changed. Report
  each flake as test-only (with evidence), production, or undetermined.
  Undetermined stays open.
- A known flake fix may wait for the next release only if the release CI
  passes. [M 2026-11-22] Push the fix to the next release as long as it
  can get through CI; otherwise fix it now.
- A fixed wall-clock deadline loses to a loaded runner. Make the deadline
  event-driven, not longer.
- A failure is environmental only when measured so (the same failure on an
  older head, or a pass once the environment is fixed).

**Pins**

- **Clean as you go.** [M 2026-11-22] The aim is not to remove everything
  (unless that really is the best approach) but to clean up as you go.
  When your work touches a pin, apply the keep test and say in
  the HANDOFF whether you kept, narrowed or deleted it.
- Keep a pin only if it guards a property with no behavioural form, a change
  needs a human to think, and its key holds only what matters (names or
  fingerprints, not line numbers; a ceiling, not exact bytes).
- Never put a pin in front of the behaviour check it protects.
- Do not unwind pins inside a closing release; an open lane re-pins as normal.
- **Rebaseline by measurement.** [M 2026-11-18] No limit is a hard cap: make
  the cheap reductions, then rebaseline. A size or count pin a change legitimately
  moves is moved by the measured amount and reported. It is never a review
  finding or a blocker. Gates that check behaviour are unaffected.
- For composer instruction text: [M 2026-11-19] A test cap exists to stop the
  text bloating, but that does not mean nothing may ever be added. Add the
  guidance the model needs, keep it tight, move the pin, report it. If a
  builder trimmed guidance to fit a pin, the HANDOFF says so.

**Evidence discipline**

- Exit codes come from files, never a pipe: AGENTS.md § Test Verification
  Policy.
- Exit 5 (nothing collected) is a broken instrument: fix the paths and re-run.
  Never count it.
- Worktree imports: AGENTS.md § Gotchas (both source roots; check both
  `__file__`s).
- Red results from a disk-full window are not results.
- Timing- and lease-related behaviour that passes on an idle machine is weak
  evidence. Test it pinned to few cores under load.
- For any per-turn or per-call path, assert the growth ratio at two sizes, not
  one size. Unbounded growth with session or graph size has been the
  recurring defect.
- **No alarm is dropped unnamed.** [I 2026-12-19] A decision taken past a
  tool's alarm (a checker's MISSING list, a gate's flag, a warning) names the
  alarm, its count and what happens to each part: included; deferred, saying
  where and why; or false, with the evidence. Case 2026-12-18: a test
  selection set a checker's MISSING list aside without naming it, and a red
  was found a day late.

**Environment**

- [M 2026-11-21] Agents are authorised to install and configure as needed so
  that the tests reflect the correct environment. Install the way CI does (for
  example `npm ci` in the frontend directory, `npx playwright install
  chromium`) and say what you installed.
- This never covers `uv pip install` or `uv sync` in a worktree: that clobbers
  the shared venv. It is not approval to change code or pins.
- When the shared venv's installed metadata lags the release version (after a
  version bump, or when it points at a worktree), any lane may refresh it
  from the main checkout with `uv pip install --no-deps -e .`, then check
  that `importlib.metadata.version('elspeth')` matches `pyproject.toml`.
  Stale metadata has produced false test failures.
- A browser test suite with no `node_modules` fails as file-not-found. That is
  environmental.

**Live provider runs**

- The tutorial is an acceptance gate for every skill-text or tool-surface
  change. Run it end to end on the candidate and on the base with the same
  model, and compare completion, turns, time, provider calls per transition
  and the final graph.
- Clear every live run with the integrator first; acceptance runs have
  priority on the provider budget. Every report states whether provider calls
  went out; probes that need no live model stop before the provider or use
  fakes.
- A lane-private local server with no prompt guard service configured needs
  `ELSPETH_WEB__COMPOSER_PROMPT_GUARD_MODE=debug-when-unconfigured` in its own
  start script or process environment, never in a tracked file. Say in the
  run report which guard mode the server ran in.
- [M 2026-11-22] The maintainer runs live tests on DeepSeek partly because it
  is more chatty and its reasoning is visible. Quote a few of the model's own
  statements in run reports.

## 7. The box

"The box" is the one shared machine. Every agent session, every local test
run, the Codex sandboxes and the self-hosted CI runners share its CPU, memory
and disk. The custody-holding integrator sets its limits; the rules below are
the integrator's order rules [I] unless marked [M].

**Limits**

- The box limits (worker cap, core range, most test paths per run) live in one
  place: the runner's config file, `run.conf`. This book does not restate the
  numbers. When the limits change, the custody holder changes them in
  `run.conf` (Departures adds and removes its lanes, section 5), and the next
  run picks them up.
- One broad test run at a time across all sessions.
- Run tests through the runner. Ask the custody holder only for exceptions:
  more than one broad run, exclusive use of the box, or a run outside the
  runner. The holder measures the machine total with `ps` before granting one.
- At least 12 GB of memory available (`free -g`, the "available" column)
  before a broad run starts. [M 2026-11-23] The figure means memory; the disk
  shortage that once also applied has been fixed. Still read `df -h /` before
  a broad run, and stop if the disk is nearly full. The runner's own start
  floors are in run.conf.
- Static checks take no lock.

**Locks**

- The runner takes the shared box lock (and so does the full gate with its
  opt-in `--lock` flag). A per-session cap does not add up to a
  machine cap.
- Use the lock path the runner uses. Why: a brief once used a
  different path for the same lock name, and runs went unserialised for a
  day.

**The coordinator owns the runner**

- The custody holder owns one runner, `run.sh`, with its config `run.conf`
  beside it, and every lane runs tests through it:
  `run.sh <lane> <label> <test files...>`. The runner reads `run.conf` (the
  lane-to-worktree map, worker cap, core range, path limit) at the start of
  every call. It takes the shared lock, pins to the core range with
  `taskset`, checks the stop file before starting and again once it holds
  the lock, checks that `elspeth` and `elspeth_lints` import from the lane's
  worktree, and writes `logs/<label>-<timestamp>.log` and a `.exit` file
  beside it. It deletes its basetemp on exit 0.
- It refuses no path at all (pytest would run the whole suite), directories,
  paths outside `tests/`, globs and more paths than the limit. Every refusal
  writes a `.exit` file with exit 2, and a stop writes one with exit 4, so a
  chain that checks exit files sees it fail. Test its refusals after changing
  it.
- **Report parts, worst first.** [M 2026-12-19] When a result has parts (a
  chain's legs, a sweep's groups), report each part's own outcome, worst first
  (AGENTS.md § Reporting). Name a void part (section 2, "Results") or one
  where 0 tests ran, and any red inside it. Case 2026-12-19: a chain's VOID
  sat over a failed PostgreSQL leg.
- The runner is coordinator-owned: lanes and builders may not edit it or run
  tests outside it. Why: a briefed builder once wrote its own runner and
  launched a 75-minute run on the long lock during a release gate. A limit
  in prose can be lost or reasoned away.
- The custody holder may change the runner or its config at any time. Swap
  the script by writing the new version to a file in the same directory and
  `mv`-ing it over the old one: the rename is atomic, so a run already
  reading the old copy is unaffected. Never edit a running script in place:
  bash reads a script as it runs, so an in-place edit makes the running copy
  execute shifted bytes.

**Temp and disk**

- [M 2026-11-19] Get rid of the tmpfs and just use the SSD. Every test
  or tool run, and every brief, exports `TMPDIR=~/.pt/<session>/<lane>`.
  Pytest `--basetemp` goes there or in the lane folder.
  Nothing new goes under `/tmp`.
- `~/.pt/<session>/<lane>` is the one exception to AGENTS.md's "inside the
  project folder" rule, and it is for temp files only. It is on disk, outside
  `/tmp`. Project work (code, lane notes, reports, deliverables) stays in the
  repo or a worktree.
- Give every pytest invocation a unique temp root (add a timestamp). Why: a
  killed orphan's cleanup step once deleted a live run's database files from
  a shared temp root. `--basetemp` must be a fresh directory of its own:
  pytest once wiped a parent directory that held an exported tree. AF_UNIX
  socket tests need short roots (a 16-character root passes where a
  35-character one failed).
- A run deletes its own basetemp when it exits 0. On failure pytest keeps only
  the failed tests' directories (`tmp_path_retention_policy` in
  `pyproject.toml`). Delete those when the failure is diagnosed, at the latest
  when its fix lands; a run that was killed is deleted at once. Keep logs,
  JUnit files and exit codes. Each session prunes only its own
  `~/.pt/<session>/` folder. Why: unpruned basetemps filled the root disk to
  zero bytes and failed three sessions' runs, and red runs later left 177 GiB,
  most of it from tests that had passed.
- An exported tree (`git archive`) is deleted by the check that made it when
  that check ends. Save an edited export as a patch first. Checks of the same
  commit share one export. Why: 564 leftover exports held 89 GiB.
- Do not give mypy a new cache directory per run. Use the worktree's own
  `.mypy_cache`, or `--cache-dir=/dev/null` for a one-off. Why: 498 leftover
  caches held 48 GiB.
- [M 2026-11-30] Nothing retired stays on the SSD. At the end-of-release
  cleanup the custody holder deletes each retired integration lane: its lane
  folder under `.claude/lanes/`, its worktrees and its `~/.pt/<session>/`
  temp. A lane is retired when its release has landed or the lead integrator
  closes it. Delete means delete: look at each item; proofs, probes, test
  evidence and landed content go, with no bundles or archives. The deletion
  rules in section 8 apply.
- The verbatim log lives in its own private folder outside every run folder.
  It survives release cleanup, which never touches it.
- [M 2026-11-30] Of the retired lane's items, keep only unlanded product code
  or an item that a named pending decision depends on. Move kept items off
  the SSD to the SATA bulk disk. The custody holder names the target
  directory. Use `git worktree move` for a kept worktree so git's
  registration follows it, and check `git worktree list` afterwards.
- Why: the SSD also holds the CI runners' working space. On 2026-11-30 it ran
  out of space during a release CI and failed the running jobs; lane folders
  and worktrees under `.claude/` held about 47 GB of it.

**Runners and waits**

- **Stop files.** Every chained runner checks a stop file between batches
  and stops on a missing or non-zero `.exit` file. It names the stop path in
  its first report. When a hold arrives, read each running chain's script to
  confirm the check exists before telling the integrator the hold is
  honoured.
- **One instance per chain.** [I 2026-12-19] Every lane chain script takes a
  single-instance `flock` on its own lock file at entry, so a second copy
  cannot run beside the first. Case 2026-12-19: an unbooked duplicate run
  overwrote a lane's result files.
- **Pause order: dependents first.** [I 2026-12-19] To pause, hold the waiters
  and lane launchers first and write the runner STOP last; to resume, reverse
  the order: remove the STOP, then write the GOs.
- **No pgrep waiters.** `until ! pgrep -f X` matches its own command line and
  never exits. Wait on an `.exit` file the run writes, on `$!` polled with
  `kill -0`, or with the harness's background-task notification. Never start
  a waiter with its cwd inside a worktree you will want to remove.
- **`scripts/wait-for`** replaces hand-written waiters and is the way to
  wait: `--exit-file <path>`, `--pid`, `--lock` or `--file`, with optional
  `--stop-file`, `--interval` and `--max-wait`. It never matches its own
  command line and prints why it stopped: exit 0 means the condition was
  met, 4 the stop file appeared, 124 the maximum wait passed (it reports and
  leaves the run alone), 2 a usage error.
- **Stopping your own run.** The runner starts each run in its own process
  group and writes `<log>.pid` (pid, pgid, start time, cwd).
  `scripts/stop-run --pidfile <file>` stops only that process group, checks
  the recorded identity first (`--dry-run` lists the members and signals
  nothing), and exits 0 when the group is gone, 5 if any process survives
  the grace period, 2 if it refuses (nothing signalled). Stopping your own run that way needs no concurrence;
  anything else, including another session's processes, is
  justify-and-concur work (section 8).
- **No `timeout` wrappers or watchdogs.** Self-stopping wrappers count as
  kills (section 8), and a stopped pytest can leave orphans. Put this line
  verbatim in every builder brief: "Never wrap a command in `timeout` or any
  self-terminating watchdog; if a run must stop, ask your session." Tests
  turn a hang into an in-process failure (a daemon helper thread with a
  bounded join, then assert).
- **Poll the disk, not only messages.** Task notifications get lost. While
  agents run and no waiter covers a run, check lane folders for new `.exit`
  files, write times and processes (`/proc/*/cwd`), and wake an idle agent
  with the measured state. Why: four agents once idled three hours on lost
  notifications with all work uncommitted.
- **Holds.** When the custody holder sets a hold, running rounds finish and
  nothing new launches until it clears. [I 2026-12-19] After a pause or
  standby from the maintainer, the lead may resume enduring-cost work within
  its own scope, and every role acts on the lead's bring-up; it doesn't hold
  for his direct word. When the lead has his resume word, the bring-up quotes
  it. "Wait until the maintainer tells you to resume" is not an end of its
  own, so the lead's bring-up ends it. A pause he set with its own end (a time
  or event he named) ends at that end. The lead ends one earlier, or lifts a
  hold he set on lanes, only when it is on lanes, the lead knows his reason
  and that it no longer holds, and a formal peer review has passed; if it is
  unclear, it stays. A tool mode he paused and signing clear only on his word,
  and decisions reserved to him stay his. Case 2026-12-19: a role held a
  bring-up for his own word, citing an older wording of this rule that let a
  hold he set clear only on his word. Stop a queued waiter with a hold-file
  check in its script, not with a signal. The maintainer may also reserve the
  box for one release or one lane until it ships.
- A lane told to use no box resources runs no tests, measurements or builds;
  its claims stay "by reading". OPEN: an earlier allowance for such a lane to
  run ruff was withdrawn pending the maintainer's answer, and no answer is
  recorded. Until there is one, run nothing.

**The CI runners**

- The self-hosted CI runners run on the box and are limited by disk writes.
  [M] Do not re-enable extra runners or raise CI parallelism without asking
  the maintainer. Prefer more workers per job over more concurrent jobs.
- [I 2026-12-16] The full gate runs alone on the box: no other runner run and
  no CI job. Its worker and free-memory limits, and when they end, are in the
  current-rulings file. While a release's CI runs, peers run one run at a
  time, through the runner, at the reduced worker cap the custody holder sets
  in its config, with no broad runs, no Playwright suites and no new Codex
  launches.
- [M, recorded for one release] When it is pushed, all local testing must
  stop until CI clears. Ask the custody holder whether this applies to
  the push you are making.
- The shared venv's editable install can be re-pointed silently (a Playwright
  web server's `uv run` in a worktree does it). Check that `elspeth.__file__`
  in the main venv resolves to the main checkout; restore it and tell peers.

## 8. Processes and CI

**Justify and concur**

Routine destructive work on something you do not own, or cannot cheaply undo,
needs a written case and an independent concurrence before it runs. [M
2026-12-14] [I 2026-12-15] One exception: when the memory watch alerts, stop
this repository's runner and CI test runs at once, then record the case and a
second agent's independent check afterwards, in full. Other repositories'
processes stay the maintainer's decision. The case shows the command is
required, correct and proportionate; the concurrence shows a second agent
re-checked every fact the case relies on. Together they are what gives the
harness's action classifier the confidence to let the command run. The intent
is to catch mistakes, not to police: no agent is presumed hostile.

- **Scope.** Actions the agent does not own or cannot cheaply undo: process
  kills, CI cancels on the self-hosted runners, cleanup and deletion
  (worktrees, branches, lane folders, temp that is not yours), stopping or
  changing another session's work, and changes to shared state. Tailor the
  facts you state to the task.
- **Exempt.** Your own, cheaply reversible actions need neither a case nor a
  concurrence: stopping your own run with `scripts/stop-run`, stopping your
  own harness task through the harness, deleting your own basetemp, tidying
  your own unpublished commits in your own worktree.
- **The concurring agent** is the agent with the most context. For a lane,
  that is the lead integrator (a session, never your own subagent); any other
  peer is not enough. For the lead integrator's own kills, cancels, deletions
  and close-outs, it is the most relevant agent available, or a fresh
  independent reviewer started for the purpose. With no identifiable lead
  integrator, nothing is killed or deleted. In this section "the checker"
  means the concurring agent.
- **The full exchange, never shortened.** The ceremony is what makes it
  work, so neither side summarises.
  1. The requester states the exact command as it will run; why it is
     **required**; why it is **correct**, as a list of the facts it relies
     on, each with the evidence that shows it (the command run and its
     output); and why it is **proportionate** (the smallest action that
     works).
  2. The checker re-checks each fact independently, with its own evidence,
     and replies: "I confirmed <facts>; therefore <exact command> is correct,
     required and proportionate." If any fact does not hold, it objects and
     names that fact.
  3. The requester re-checks identity immediately before running (for a
     process, its start time), runs exactly the concurred command, and
     reports the outcome to the checker. A changed command needs a new
     exchange.
- **The limit.** Justify-and-concur is for routine destructive work. It
  never unlocks an action class the harness classifier refuses on its own
  threat model (data exfiltration, for example); those are not attempted.
  Nor does it replace the maintainer for hard-to-reverse actions (below).

Send the exchange as messages, or write it to the lane folder and point the
message at it. Template:

```text
REQUEST <label>  from <listed name>  to <checker>
Command (exact, as it will run):
  <command>
Required (why it must happen, and what happens if it does not):
  <reason>
Correct (each fact the command relies on, with its evidence):
  F1 <fact>        evidence: <command run> -> <output>
  F2 <fact>        evidence: <command run> -> <output>
Proportionate (why this is the smallest action that works):
  <reason, e.g. gentlest signal, exact PIDs, one branch>

CONCURRENCE <label>  from <checker>  to <requester>
Re-checked with my own evidence:
  F1 <fact>        my evidence: <command run> -> <output>
  F2 <fact>        my evidence: <command run> -> <output>
I confirmed F1 <fact> and F2 <fact>; therefore <exact command> is correct,
required and proportionate.

OBJECTION <label>  from <checker>  to <requester>
F<n> <fact> did not hold: <command run> -> <output>. Do not run <command>.
```

- **CI is a process.** [M 2026-11-23] He does not see how locally hosted CI
  could be anything other than part of that. A CI cancel on the self-hosted
  runners falls under this rule; do not ask the maintainer.
- **End-of-work cleanup.** Removing the worktrees and branches left over once
  a piece of work is finished, because it merged or because it only ever
  read, is justify-and-concur work with the lead integrator as the checker.
- **Merged means durable anywhere.** [M 2026-11-23], asked whether this covers
  the integration branch: yes. A branch whose work already survives safely
  on another branch is not needed, and there is no point keeping two or three
  copies. Reading (the lead integrator's): durable means pushed to
  origin. A containing branch that exists only locally does not count.
- **The facts a deletion case states.** One of:
  - merged: the tip is an ancestor of a pushed branch that holds the work
    (`git merge-base --is-ancestor <tip> origin/<branch>`, against the origin
    ref after a fetch); for a squash or rebuild, the content difference
    against that pushed branch is zero, or only what the landing integrator
    recorded;
  - read-only: no commits or unique content beyond its base;
  - superseded (the lead integrator decides): verified semantically, not
    just by `git diff` or cherry-pick, that the integration branch or main
    does the same thing or better (section 5, "Closing order");
  and for every tree: clean `git status`, ignored content inspected and not
  needed, and not in use.
  [I 2026-12-14] Then use `scripts/worktree-cleanup.sh`, never a raw
  `git branch -d`/`-D` or `git worktree remove`: a landed branch with
  `--delete-branches` and `--branch`, a superseded one through a
  `--superseded <file>` verdict (one branch per file, or every branch named
  in one run). Report each tip hash.
  - Why: the script checks that a branch has landed or carries a recorded
    verdict before it deletes anything; a raw delete skips those checks.
- **Hard to reverse stays with the maintainer:** the list in section 2 ("What
  always goes to the maintainer"), and anything the checker is unsure of.
- Why: a parent-PID walk once sent SIGTERM to every session on the box. Single
  sessions have also misattributed runs and mistaken their own `pgrep` shell
  for a new run. The safeguard is the second pair of eyes.

**How to kill a process**

Your own run stopped with `scripts/stop-run` needs none of
this. For any other process:

1. Take a read-only snapshot: pid, ppid, start time, cwd, command line,
   children, lock holders, and `/proc/<pid>/task/*/wchan`.
2. Send the checker a justify-and-concur request: the exact kill command,
   and for each PID the facts (command line, cwd, parent, start time, why it
   is the process you mean) with the evidence that shows them.
3. The checker re-checks each fact with its own `ps` and `/proc/<pid>/cwd`,
   then concurs in the full form or objects.
4. Re-check each PID's identity (its start time) immediately before
   signalling.
5. Signal only the confirmed PIDs. Use the gentlest signal that works
   (SIGINT lets pytest tear down), one signal, then re-check. Escalate to
   SIGTERM, then SIGKILL, only with the checker's concurrence (name the
   escalation in the request if you expect it). A pytest whose event loop
   absorbs SIGINT needs SIGTERM.
6. After-check: every confirmed PID is gone, its children exited with it,
   ports are free and the tree status is unchanged. Report what was stopped.
   A kill made without a concurrence is disclosed with exact PIDs, time and
   signal.

- Exact PIDs only. Never walk from a parent: an orphan's parent is PID 1.
  Never kill by pattern (`pkill -f`). Refuse any PID at or below 1 and any
  agent harness process.
- **The Bash guard.** [M 2026-11-23] Block those shapes as well, with a
  message saying to speak to the lead integrator for authorisation.
  `.claude/hooks/bash_guard.py`, run before every Bash tool command, refuses
  `pkill`, `killall`, `kill -1`, `kill 0`, `kill -- -PGID`, `kill $(...)`,
  `xargs kill` and `killpg`, including behind wrappers such as `sudo`,
  `timeout`, `bash -c` or `eval`, and points here. Python run with `-c` or
  fed by a heredoc is parsed, so code that calls a group kill is refused
  and code that only mentions one runs. It refuses `git commit --amend` only
  when HEAD is published (on a remote-tracking ref, or pushed earlier in the
  same command line); amending unpublished work runs. [M 2026-11-23] Blocked
  at his request because a few early losses happened that way, git commands
  that discard working-tree changes are refused in the main checkout, which
  sessions share: `checkout -- <path>` and `checkout <ref> -- <path>`,
  `checkout .` and `checkout -f`, `restore` (except `--staged` alone),
  `reset --hard`, `stash` (except `list` and `show`) and `clean` (except
  `-n`). In a worktree they run. A target the guard cannot read (a variable
  or a `$(...)` substitution) counts as the main checkout: name it literally
  (`git -C <absolute worktree path> ...`) or run the command from inside the
  worktree. It checks only what the shell would run: quoted text, comments
  and heredoc bodies that no shell or Python reads are ignored, so a commit
  message or a grep that mentions these commands still runs. A kill of
  explicit numeric PIDs (`kill -TERM 12345`) still runs. The guard is a backstop for slips, not a lock: it does not see
  Codex, scripts that stop their own children, or commands typed by hand, so
  this procedure still applies to all of them. If the script is missing,
  commands run unguarded with a warning ([M 2026-11-23] a warning is
  acceptable). A refused kill is never retried in another form; take it to
  the checker. If the guard refuses something that is not a kill, tell the
  lead integrator so the guard can be fixed.
- For an orphan, stop its shell first, then pytest, so its cleanup step
  cannot delete a live run's files.
- A script that stops processes other than its own run counts: name the
  PIDs in a request before the run, or have the script print them and wait.
- An order to another session to stop work is justify-and-concur work.
- **Subagents never kill.** They send the PID table to the session that dispatched them, which makes
  the request to the checker and returns the concurrence. Put this in every
  brief.
- Stopping one of your own harness tasks through the harness is not a PID
  kill. If unsure, ask the checker anyway.

**CI cancels**

- Cancelling runs on superseded SHAs and Dependabot runs is routine
  justify-and-concur work.
- Keep CI on the current PR head and main's post-merge push CI.
  Cancelling the first blocks the merge. Cancelling the second blocks the
  image publish. Both are undoable (`gh run rerun <id> --failed`), but a
  re-run can take several hours. Cancel them only when the box must shed
  load, with the checker's concurrence, and re-run before merging or tagging.
  [I; on 2026-11-23 the maintainer replied to this alignment with the
  order-rules ruling in section 2]
  - This replaced "never cancel push CI on a PR head or main". The cost
    advice behind that rule still stands.
  - Why: a cancelled push run on a PR head once left the PR blocked with "5 of
    5 required status checks are cancelled" despite green PR CI. A cancelled
    post-merge run on main once made the image build fail.

**Stack shock: unwind, account, replan, resume**

**Definition.** [M 2026-12-19] A stack shock is the state in which the stack
can no longer take in the changes it needs without disruption; a small P3 fix
dropping out of the stack does not count unless the rest of the stack was
waiting on it.
[I 2026-12-19] So an event or a slip is a stack shock only when it is
load-bearing: it blocks the rest of the stack or the release. A slip that
blocks nothing else is a normal re-rank,
which the tower ATC handles without this procedure: [I 2026-12-19] ready
items may pass the slipped item, with no rebase and no change to any other
item's base or relative order. That is the holding pattern below, not a
replan; anything more needs the sequence shown not viable.

**Why.** [M 2026-12-19] An order to stop everything for a green branch could
not, by definition, be absorbed gracefully: branches came to a graceful halt,
and over a day of compacted contexts their state vanished from living memory.
[I 2026-12-19] The danger is not the
pause: the branches stopped gracefully,
but their state lived only in agents' context, and compaction erased it. A
plane's state must survive compaction,
not just the pause. Every manifest entry is a FILE (a resume note plus a
durable commit or a ruled recipe) that an
agent with no memory of the work can read. A plane whose only record is an
agent's recollection is not accounted
for, however gracefully it stopped.

**A slip: hold, don't replan.** [M 2026-12-19] As with aircraft: a plane two
minutes behind schedule does not justify redrawing the whole landing order,
since redrawing it would cost more, and risk more, than the small delay
itself. So a slip slows the whole stack down rather than triggering an
immediate replan, and a replan follows only once the present order is shown
unworkable. [I 2026-12-19] On a missed ETA or deadline:
- **Hold.** The ATCs keep the sequence: the landing order, the branch bases
  and the queue order stay as they are. Later items wait in order. Nobody
  re-orders, rebases, re-cuts or splits because of the slip alone.
- **Measure.** The Ground and Tower ATC records why it slipped and gives a
  dated re-estimate.
- **Replan only when the sequence is shown not viable:** a blocker that
  can't finish, a broken dependency, a new P0, or repeated slips on the same
  item. The Ground and Tower ATC proposes the replan (a re-order, a rebase
  wave, a split or a drop) to the lead, naming which condition holds and its
  evidence. The lead decides, because the landing order is the lead's. A
  replan that stops or invalidates work others depend on runs the procedure
  below from step 1.
- **A free change is always allowed.** [M 2026-12-19] This changes no other
  ATC policy: a change that costs nothing can always be made. [I 2026-12-19]
  A re-order or rebook is free when it causes no
  rebase, disturbs no item's base or relative order, and loses no slot time.
  A free change needs no viability case, slip or not. If in doubt, it isn't
  free, and the Ground and Tower ATC proposes it to the lead.
- **Idle slots.** Filling an idle slot with work that moves nothing in the
  sequence is not a replan. A lane behind the slipped item keeps building and
  running its own work; it lands only in order.

**Triggers.** [I 2026-12-19] Declare a stack shock on either of these:
- (a) An event that invalidates the plan. It counts only if it stops or
  invalidates work that other ranks or the release depend on: a pause, halt or
  freeze; a change of order or scope from him; a token or vendor loss; a box
  event (memwatch stop, disk, runner STOP, reboot); a lost essential function
  (the set the lead rules, in the current-rulings file: primary work stops,
  and each lane sends one "stopped" message to the steward or the lead;
  manager work carries on; a function outside the set stops no lane, and the
  lead recovers it); a CI runner loss. A fleet-wide pause always qualifies,
  since it stops every rank at once. A pause or loss that touches only a leaf
  is a re-rank.
- (b) Slow onset: a load-bearing dependency shown not viable (the holding
  pattern above). The age and staleness flags in the ATC's tracking tools put
  an item on hold for assessment; they are not themselves a trigger. A P3 or
  leaf slip is not a trigger.

**Who declares.** Anyone may raise one. The lead declares it as one ruling
line: the trigger, the time from a date
call, and the scope (the whole fleet, or named lanes). Every fleet-wide pause
he orders is a stack shock by default,
so the procedure is never skipped for a "short" pause. A narrower pause is
judged as load-bearing or not. On every
pause, shock or not, no in-flight work exists only as uncommitted files ([M
2026-12-07], the freeze purpose).

**The manifest: every plane, from live sources only.** A plane is anything
that holds work or will act on its own.
Its key is its IDENTITY, never its state: being dirty, armed, running or at a
rank are fields. Committing a lane's
work must not delete a key, and a renumbered order must not either; otherwise
the success path goes red.

| Kind | Key (identity) | Live source |
|---|---|---|
| branch | `branch:<name>` | `git for-each-ref refs/heads`, ahead of the line |
| worktree | `tree:<path>` | `git worktree list --porcelain`; `git status --porcelain --untracked-files=all` (untracked included). Every tree is listed, including one on a landed branch. |
| waiter | `wait:<GO path>` (one waiter per GO path) | the waiter's log, last line (fired, stopped, expired or held); a record alone can't tell fired from never armed |
| launcher | `launch:<record path>` (stopping a waiter leaves its launcher waiting until its own cap) | its pid record |
| chain | `chain:<exit-file path>` | the runner's `.exit` file and the run log |
| work package | `wp:<WP>` | the work-package and branch registers |

Fields per plane: the owner (the register's owner of record, never the owners
file alone); the durable state (a commit sha on a named branch, a
`wip:` commit included; or, only for a tests-only base tree, a recipe in the
resume note, when the base sha and the
overlay source sha are both reachable from named refs and the tests diff is
measured empty); the resume note (a path); the disposition
(continue, hold, re-plan or retire). Retire means land, supersede, or delete
under justify-and-concur; unlanded
product code is never deleted for convenience. A tar or a patch on disk is not
a durable state: it is not a commit
on a named branch, and it is outside the registers and the cleanup script's
view.

Who fills what: Ground runs the manifest script, which fills the key, kind,
live source and measured state. Each
owning lane fills its owner-side fields (durable state, resume note, proposed
disposition) in its own resume note,
which the script reads back by key; lanes write no manifest rows directly.
Departures supplies the armed and running
planes. Ground lists unowned planes (orphan branches, detached trees with no
note, waiters with no record), and the
lead assigns an owner or a disposition; silence never assigns one.

**The conservation check.** A key in `before` is accounted if it is still
present in `after` with a durable state
and a disposition, or if it has a git-checkable successor: its work merged on
the line; a wip sha on a named branch;
for a fired waiter, its run-log row together with its log's "GO written" line
(a used GO file is removed by design,
so it is not the successor, and every GO removal is listed in a removal
manifest); for a stopped waiter, a recorded
stop or a re-arm on the same GO path; for a launcher, its chain key or its
recorded stop; for a chain, its `.exit`
file and run-log row; or a recorded retirement made under justify-and-concur.
A waiter that expired at its cap (in the waiter script's
header) with no re-arm is red. A held waiter is a live plane, never a
successor.
- Red if any `before` key is unaccounted, or any `after` key lacks a durable
  state or a disposition. New keys are listed, not red; new work started
  during a shock is a finding for the lead.
- Compare keyed sets, not counts: one plane lost plus one added leaves a count
  unchanged. The check fails closed: an unreadable source or a failed git
  command is UNKNOWN, which is red. The script's mutants are real losses (a
  key deleted with no successor, or one swapped for another).
- The check runs twice: after the unwind (every plane durable before anything
  resumes) and after the resume (nothing lost in the replan). A red goes to
  the lead; nothing resumes on a red.

**Replan, then a controlled resume.**
1. Unwind, per lane: reach a coherent point, make a `wip:` commit, leave a
   clean tree, stop queued runs, and write the resume note. Commit untracked
   work, or put a recipe in the note for a base tree. List every armed waiter
   by its record.
2. The manifest and the first check (Ground, then the lead on reds).
3. Replan: the tower ATC redraws the landing order against the new constraint;
   the lead rules the order and each disposition, and policy and coordination
   records the rulings. Departures clears the used GOs and re-books against
   the new order. A waiter armed under the old plan is re-armed or stopped by
   its own STOP file, never left to fire into a plan that no longer exists. A
   launcher stops by its own STOP file too; otherwise it is a stranded plane.
   A re-arm fires at once if its trigger already exists, so re-arm only when
   the new order puts that run next. Re-booking needs Ground's recorded facts
   and the worktree locks, and a replan that moves the line voids Ground's
   recorded facts for that booking until Ground re-measures them. A pause
   without a runner STOP keeps armed chains running by design; if the replan
   must stop them, Departures stops each waiter by its own STOP file and
   records it for re-arming, and never writes the runner STOP, which is the
   lead's.
4. Resume: lanes resume from their resume notes in the new order, under the
   first-step lines of the lead's resume page. The second check then runs, and
   the lead closes the shock with one ruling line: the before and after
   counts, the reds (expected 0) and the retirements.

| Role | Does |
|---|---|
| The lead | Declares the shock; assigns owners for unowned planes; rules dispositions and the new order; closes it. |
| Ground | Runs the manifest script; keeps the register rows, including dirty trees and worktrees with no branch (path, HEAD, owner, src/tests split, durable state); runs both checks. |
| Tower | Reads the age and staleness flags every sweep. On a slip, holds the sequence and gives a dated re-estimate. Redraws the landing order only for a replan, for the lead to rule. |
| Departures | Keeps the armed and running planes, the bookings and the fired runs, each readable by key; after the replan, clears, re-arms or re-books. |
| The reviewer | The independent second check: per shock, checks a random sample of planes (five) against git. |
| Policy and coordination | Records the lead's ruling lines (declaration, rulings, close). |
| Lanes | Unwind to a durable state; fill their plane fields in their resume notes; resume in the new order. |
| The tooling specialist | Builds the manifest and check script, with controls. |

## 9. Subagents and models

- **"You" includes your own subagents.** [M 2026-12-19] Subagents an agent
  prompts, and that report to it, are part of that agent: a direction to "you"
  generally means you and your personal subagents, and their errors are yours.
  Another agent's subagents are never "you", so a second check stays
  independent. [I 2026-12-19] Whoever decides or records reads the decisive
  part in person before acting, and the lead's merge, push and delete commands
  are in person too.

**The current model rule**

- The maintainer sets the model rule and memory holds its current form,
  with model ids and efforts. In outline: building, running and measuring
  run on Codex; orchestration and review run on Claude Opus at high effort or
  above; the top-tier review model is kept for the highest-value final
  review only, at medium effort.
- **The leadership team's own work.** [M 2026-12-14] The leadership team may
  delegate hands-on work to Claude Opus and Sonnet, to get more out of the
  harness (for example, running complex workflows instead of calling Codex
  from the command line). This is permanent. [M 2026-12-14] A product work package is
  implemented by a lane on Codex sol; Claude orchestrates and reviews. A
  support role never runs a package itself.
  - Why: [M 2026-12-14] the leadership roles are more complex and may need to
    work closely with subagents (retasking, reviving them), which needs the
    harness's tighter integration. Lane work, debugging and other complex
    tasks included, comes in larger chunks of work that suit Codex;
    leadership work needs the tighter subagent integration.
- **Crunch and judgement.** [I 2026-12-19] Mechanical crunching (extracting,
  counting, inventories, classifying by a mechanical criterion, with raw
  cites) goes to a cheaper model. Judgement (grades, keep or remove, who
  decides, whether meaning survived, where a rule came from) stays with a
  stronger model or the role itself, which re-measures the decisive facts, in
  person or through its own subagents (they gather; the role decides, and
  stays responsible for retasking them until the evidence answers the question
  or its absence is confirmed by a controlled measurement). A check of a
  decision you would regret getting wrong runs as a separate agent,
  cross-vendor where the reviews below require it. Case 2026-12-19: a cheaper
  model's extraction held, while its judgement calls failed in every case
  checked.
- **Design and wording.** [M 2026-12-13] There is no special author for
  composer instruction text (skill, tool descriptions, hints); it is written
  under the ordinary model rule above, with the change it belongs to. Earlier
  special-author rules are revoked.
- New dispatches follow the rule. In-flight agents finish as they are. Do not
  interrupt a builder mid-change to switch model; its next task goes to a new
  agent briefed from the lane files.
- Forks inherit the parent's model, so do not fork for hands-and-feet work.
- The commit trailer names the model that actually did the work.

**Briefs**

Every brief names:

- the integrator, by listed name;
- the ATC, by listed name, to be told of the branch and copied on every new
  sha, on READY and on every bug; and the command-and-control stop rule
  (section 2), verbatim;
- the scope, files, and what not to change;
- acceptance: red on base, green on the lane, the named tests;
- where to write findings: AGENTS.md § Subagent Reporting (a lane-folder file;
  return its path and a short summary);
- the allowed write locations, and that the tree must be clean at the end;
- the box rules: tests only through the runner (`run.sh <lane> <label>
  <files>`), `TMPDIR` under `~/.pt/<session>/<lane>`, prune on green, the
  stop file, waits on `.exit` files;
- the no-`timeout` line and the no-kill rule, verbatim;
- no memory writes, no CHANGELOG edits, no `--no-verify`, no suppressions;
- that any session schema epoch or CHECK constraint change is named in the
  hand-off and in the proposed upgrade notes;
- that every measurement names the view or configuration it used.

**Reviewers and claims**

- Brief a reviewer with the code, not with your conclusion. Review is
  independent only when the context is.
- Review scaled to risk. [M 2026-12-14] Generally, a final review comes from a
  different vendor from the author's. [I 2026-12-15; 2026-12-17] Product code
  is the shipped package `src/elspeth`, plus `elspeth-lints/src` where it
  gates the product; test files are outside it wherever they sit, including
  the frontend `*.test.ts(x)` files under `src/elspeth`. Product code, and any
  gate that blocks work or changes state wherever it lives (tests, scripts or
  tooling), always gets that final review, kept light for a mechanical diff.
  When only one vendor is in use, the final review comes from a separate agent
  that neither built nor first-reviewed the change, and the evidence says the
  review was one-vendor. Any other non-mechanical change (tests, agent
  tooling, scripts) gets a risk-scaled review by someone other than the
  author, which may be the lead's landing review. Any other mechanical change
  (pin moves, renames, dead code, docs) gets the author's diff check only,
  with no review file. A review agent's risk review is written to a file. [I]
  When the lead's landing review is the one used, the lead's landing record
  counts as the review file when it names the sha, the checks run and the
  findings. The reviewer must not edit; when the reviewer can write, hash the
  diff before and after (`git diff HEAD | sha256sum`), and a changed hash
  voids the review.
- Treat a subagent's decisive claims as claims. Verify them from the evidence
  before you hand off. Record each finding as CONFIRMED or REJECTED with
  evidence; only confirmed findings get a fix round.
- A "no finding" from a weak reviewer is not assurance on its own.
- Read-only subagents use no box resources. A subagent that runs pytest
  runs it through the runner; one that runs a build or Docker counts as a
  lane on the box.

**When review rounds converge** [I]

A package can loop: each fix round closes findings "for a stated scope",
and the next review re-registers the remainder as new findings. These
rules stop the loop without capping rounds.

- **READY is declared on quality.** [M 2026-12-19] A package is READY only
  when the latest independent final review of its final tip is clean (no
  open P0-P2 finding, and every P3 has a written disposition), after a
  further round on any non-mechanical fix. Windows never pull a HANDOFF. The
  steward signs off on the evidence (section 5), and the reviewer audits the
  sign-offs.
- **Closed or open, nothing between.** A fix round reports each finding as
  closed or open. "Closed for a stated scope" is open: record the part that
  is closed and name what remains. The one exception is a split the lead
  rules. The remainder becomes its own registered row, with an owner and a
  priority, and the original closes, citing the split.
- **Close the class.** [M 2026-12-07] Sweep for related bugs; do not fix
  each instance alone. Before fixing, the builder states the invariant the
  finding breaks and sweeps for every same-shape site from a measured list,
  not from the reviewer's examples. It fixes each site or registers it, and
  adds a test or gate that fails on a new instance, proved by one planted
  mutation.
- **Review the class.** The next review's brief carries the previous
  round's class statements. The reviewer checks each class is closed across
  the tree the package touches, not only the changed lines. This is still
  not a re-review of everything (section 5): the scope is the named classes.
- **Escalate on residuals.** After each review, the ATC measures the
  residual share over P0-P2 findings only: the P0-P2 findings that reopen
  or extend one the previous round claimed closed or partial, divided by
  all P0-P2 findings in that round. [I 2026-12-19] P3s and nits are left
  out of both counts, so they cannot dilute the share: the rule tests
  convergence on what blocks the release. At 50% or more, no fix round is
  dispatched automatically; the ATC raises it to the steward and the lead
  the same day. The lead decides:
  - an architect shape re-check, by a reviewer not anchored on the earlier
    rounds;
  - a ruled split; or
  - another round, with its reason.
  The 50% figure is a starting value, to be revisited as data accumulates.
- **No cap.** [M 2026-12-13] There may be several final reviews before a
  package lands. These rules apply at every review step, the final review
  included. A finding left open there cannot land as closed while it is
  P0-P2 ([M 2026-12-13] no release ships with P0-P2 open).
- **Measure it.** The ATC's status record for each package carries, per
  round: the findings by grade, the P0-P2 residual share, the open P0-P2
  count and a dated ETA. [I 2026-12-19] The record is what prompts the
  escalation above: a package whose rounds are closed one class ruling at
  a time can still fail to converge, and only the per-round share shows it.
  The rule is judged by the residual share falling, not by raw counts.
  [I 2026-12-19] A defect found at or after landing that the package's own
  review loop should have caught is recorded against the package and
  against the steward's sign-off; the lead sets the reviewer's audit rate
  from those records.

**Codex specifics** (live while Codex does hands and feet)

- Invocation: `codex exec -m <model> -c 'model_reasoning_effort="<level>"'
  -s workspace-write -C <worktree> --add-dir <lane dir> -o <file> - <
  prompt.md`. Add only the lane folder and `~/.pt/<session>/<lane>`; never
  `--add-dir $HOME`, which exposes agent settings and memory.
- Codex's lighter model implements, runs and measures. Its stronger model
  analyses and reviews at medium reasoning effort at least, high for
  important code (credentials, persistence, provider request building,
  audit). The model ids are in memory.
- A Codex launch needs no slot; its tests go through the runner like any
  lane's. Ask the custody holder only for an exception (section 7).
- Codex runs pytest only on named test files, never a directory, and stops
  rather than start anything expected to take more than a few minutes. Broad
  gates run outside the sandbox.
- The sandbox has no network sockets. Socket tests are "not run (sandbox)",
  never "failed". Exclude known socket-server tests from Codex runs.
- The orchestrating session commits; Codex never does.
- After each round, list leftover sandbox processes and stop stale ones with
  the checker's concurrence (section 8).
- Codex review findings are claims: check them cheaply from the evidence.
  Spawn a stronger reviewer only when the evidence cannot settle one, and say
  why.
- **Provider safety filter.** [M 2026-12-18] If a Codex run trips the
  provider's security filter, send the same brief, byte for byte, to a Claude
  Opus agent and tell the integrator. Do not stop to ask. Never reword a brief
  to get around a filter. A separate line above the brief that states a house
  rule, such as a box limit, is not a rewording. The run loses its
  second-vendor review: say so, and say which models ran. If the Opus run
  is refused as well, stop and ask the maintainer.
- Lane mechanics are in section 5, "How lanes run".

## 10. Public text and security

The repository is **public**. "Tracked text" means files, commit messages, PR
bodies, issues, and summary lists of entry titles. Commit messages may
include the harness attribution trailer.

**Never put in tracked text**

- the names of deployments, their environments, their organisations or their
  users;
- agent and lane session names, and personal or account names. Generic
  template labels in launch lines and examples, such as
  "Lane A", "ATC" or "Integration Lead", are allowed;
- `/home/<user>` or `/Users/<user>` paths (write `~/.pt/<session>/<lane>` or
  `<repo>/...`);
- any description of how a control, guard, approval, redaction or admission
  check can be bypassed, weakened or wrongly credited, until its fix has
  landed and the maintainer clears it;
- numbers, file:line references or labels of private items.

**How to apply**

- Check every item you take from a private source (ledgers, lane files,
  memory) before it goes into tracked text. Private sources are not always
  marked, so check each item. When unsure, list the entry ids and ask the
  release integrator or the maintainer.
- **Defensive and protective controls.** [M 2026-11-22] The two differ in an
  important way. A defensive control enforces a standard the project itself
  answers for, and the project may not depart from it. A protective control
  upholds a standard that belongs to someone else, which the project
  supports where it can.
  - Defensive (authorisation, path containment, review cards, audit
    integrity): no deviation; gaps are must-fix; findings stay private until
    fixed.
  - Protective (a control that helps users meet a standard they own): a
    documented limit is honest public documentation.
  - Test: does the text describe a way to get something you should not have,
    or a limit on how far we protect users from their own mistakes? Only the
    first stays private. Do not reclassify a control on your own.
- Only the maintainer decides on security risk.
- Never rewrite pushed history to fix a leak without the maintainer's
  decision. Fix the tip files and keep new text clean.
- Tidying your own unpublished commits does not relax new text: commit
  messages stay plain, and the integrator checks builders' messages before
  merging.
- Ported outside scripts are rewritten as repository tools with parameters and
  no personal details.

**Secrets**

- An agent never holds `ELSPETH_JUDGE_METADATA_HMAC_KEY` (AGENTS.md [O1]).
  Judge metadata signing never runs in CI.
- The operator signs when the package or release is complete (AGENTS.md).
  Record tier-model signature churn in each HANDOFF as an operator
  obligation.
- Stage a signature worklist (the key-free `elspeth-judge` `stage_*` tools)
  only when the maintainer asks for one, and then once, on the final tree.
  Until then, leave signature churn recorded in the HANDOFF and stage
  nothing. [M 2026-11-23] An expected-failure (xfail) signature test is not
  a defect to fix; leave it as it is.
- [M 2026-11-21] There is a key in the `.env` file for agent use. Agents may
  load the provider key from the main checkout's `.env`. Never print, paste,
  log or commit its value; refer to it by variable name. It draws on the same
  budget as acceptance runs. Other environment files stay off-limits.
- The secret scanner rescans every line of a touched file. Mark a false
  positive with `# secret-scan: allow-this-line`. [M 2026-11-20] No-verify is
  by permission only: never pass `--no-verify` unless the maintainer has
  permitted it for that commit. When a hook fails for an environmental reason,
  fix the environment (`scripts/worktree-cleanup.sh --execute --link-venv`).
- Build credential-shaped test values from parts at run time; never write the
  literal.

## 11. Composer invariants and the tutorial

The two composer invariants in AGENTS.md are absolute: the LLM does the job,
and there are no tutorial-special paths. Read them there.

- Any latency or cost change on the rootless or tutorial entry path gets
  per-transition provider-call scrutiny before it lands (AGENTS.md).
- [M 2026-11-20] He wants to make sure the tutorial is not being broken,
  because it is very compelling as it is. The tutorial is the acceptance gate
  for every skill-text or tool-surface change (section 6). A tutorial
  failure is a composer defect, never a reason for a tutorial-only path.
- [M 2026-11-18] Every change ships with the composer guidance it
  needs. Every HANDOFF names its composer guidance diff, and the skill
  tool-inventory drift check passes. [I] A change with no planner-facing
  effect says so instead. Guidance teaches; it never authors structure.
- Model-facing text is written under the ordinary model rule (section 9), as
  a set, briefed on the whole issue. The HANDOFF shows before and after, the
  pin's measured change, and the angles considered.
- The static skill names no installation-specific plugin. Installation facts
  go in the overlay or in server hints.
- Server hints to the model are a few lines of facts, never graph data, whole
  nodes or ready tool calls.

## 12. Checklists

**Starting or resuming a lane**

- [ ] Identify your release's integrator and the ATC by listed name, at every
  start and resume, after every compaction and before each new step. Either
  not listed by session name, or has not answered a message within 30 minutes?
  Stop (section 2, "Command and control"), commit WIP, write a RESUME note and
  tell the maintainer.
- [ ] Get the base commit from the integrator.
- [ ] Tell the ATC when you create the branch; copy it on every new sha, on
      READY and on every bug.
- [ ] A stop file in the run's lane folder means a general halt: start
      nothing, and wait for the lead or the maintainer to lift it.
- [ ] Create a worktree under `.claude/worktrees/`, link `.venv`, and confirm
      `elspeth.__file__` resolves inside it, with both source roots on
      PYTHONPATH (section 6).
- [ ] Link `src/elspeth/web/frontend/node_modules` from the main checkout in
      every worktree made for a landing, a trial merge, a probe or a test
      run, when you create it (`scripts/worktree-cleanup.sh --execute
      --link-node-modules --path <worktree>`; it refuses when
      `package-lock.json` differs from the main checkout's). In an existing
      worktree, check for the link before the next run. This is a practice
      learned from measured failures: a gate tree with no `node_modules`
      produced ten browser-test reds that were environmental, and the same
      class recurred in trees whose test selection reached browser tests the
      lane did not plan to run. A missing module shows up as failing tests,
      not as a setup error. A red that names the missing path is
      environmental: link it, then re-run the named tests through the runner.
      What matters is a working `node_modules` in every tree tests run in: a
      deliberate real install (`npm ci`, its exit 0 before any test leg and
      its log kept) also meets it, and a tree built to check that install
      keeps it and refuses a link.
- [ ] Set `TMPDIR` and basetemp under `~/.pt/<session>/<lane>` (temp only;
      project work stays in the worktree).
- [ ] Departures adds the lane's worktree to the runner's config;
      run one refused call to confirm the runner sees it (section 7).
- [ ] Write the brief (section 9) into the lane folder.
- [ ] On resume: re-read the lane's latest report, logs and `.exit` files, not
      the resume note.

**Handing off a lane**

- [ ] Commit validated work; tidy your unpublished commits so each is a net
      change, with the tree hash unchanged.
- [ ] Rebase or test-merge onto the line tip as of booking, run ruff and mypy
      on the overlap, then rebuild the scoped selection and run it there;
      READY waits for that run. [I 2026-12-19]
- [ ] Static checks as CI runs them, with the contracts check against a
      base: `python -m scripts.check_contracts --census-base "$(git merge-base
      HEAD origin/main)"`.
- [ ] Bug fix or behaviour change: red on base in a detached base worktree;
      green on the lane.
- [ ] Scoped tests and the add-by-name tests through the runner, with exit
      codes from files.
- [ ] Risk-reviewed change: review done, findings settled as closed or
      open (section 9), and the diff hash unchanged if the reviewer could
      write. Product code or a blocking gate (section 9), mechanical or
      not: the final review from the other vendor, or under one vendor from
      a separate agent that neither built nor first-reviewed it. Other
      non-mechanical change: a risk review by someone other than you, or
      named in the HANDOFF as left to the lead's landing review. Other
      mechanical change: your own diff check.
- [ ] Commit messages checked against section 10.
- [ ] `HANDOFF.md` complete (section 5): the six items, with the review-loop
      table ending clean at the READY sha.
- [ ] Basetemps pruned on green; no stray processes.
- [ ] READY only on quality (section 5, step 3). Send it to the steward by
      listed name, with the HANDOFF path; with no steward listed, to the
      lead, copying the ATC.

**Landing a lane (integrator)**

- [ ] Tell the ATC the HANDOFF is received; it records it.
- [ ] Check the steward's sign-off names the sha you merge (or, with no
      steward listed, check red on base and the scoped run on the tip as of
      booking yourself); for P0/P1 or a sampled package, the reviewer's audit
      cleared.
- [ ] Read the production diff in full and the decisive part in person.
- [ ] Check commit messages for public-text leaks.
- [ ] Trial-merge and landing worktrees get both links at creation (see
      "Starting or resuming a lane").
- [ ] `scripts/branch-safety-check.sh --intent merge` in the landing worktree.
- [ ] `git merge --no-ff <sha>`; run the landing gates on the merged tree.
- [ ] Record the merge SHA and what was not run on that head.
- [ ] `scripts/branch-safety-check.sh --intent push`, then a plain push.
- [ ] Tell the ATC the merge SHA; it records it.

**Releasing (integrator)**

- [ ] Scope frozen or locked as the maintainer ruled; closing list done.
- [ ] Testcontainer and timing-sensitive selections run; full gate green and
      `frozen=yes`; every red triaged.
- [ ] CHANGELOG section written from the HANDOFF blocks and checked against
      section 10.
- [ ] Leak review of the release delta; README and CHANGELOG review; fixes
      applied.
- [ ] Release SHA pushed to `release/**`, PR open, deliberately triggered CI
      green on the updated PR, and tutorial gate clean.
- [ ] Maintainer's authorisation to merge; ordinary merge.
- [ ] Main's post-merge CI green; tag the release merge; image workflow green.
- [ ] Hygiene: `scripts/worktree-cleanup.sh`, merged and superseded branches
      (section 5, "Closing order"), Dependabot; surface to the maintainer
      anything dirty, any unmerged published remote branch, and any branch
      you are not sure is superseded.
- [ ] Retired lanes deleted, or their kept items moved to the bulk disk
      (section 7, Temp and disk); report the space freed with `du` before
      and after.
- [ ] Hand over to the next integrator; tell the ATC (open delegations
      lapse); declare done to all peers.

**Taking over as integrator**

- [ ] The maintainer has appointed you, or confirmed the handover to you.
- [ ] Read the handover document, the previous integrator's ledger, the
      sections of this book the handover points to, and memory.
- [ ] Confirm box custody: who holds it, and when it passes.
- [ ] Rebuild the inventory from git: every unlanded branch and worktree,
      every HANDOFF received and its state. Sweep with `git cherry`.
- [ ] List the standing limits carried over, and the questions open with the
      maintainer.
- [ ] Tell every lane lead, by listed name, that you are the integrator and
      where HANDOFFs go.
- [ ] Tell the ATC by listed name that you are the lead integrator; open
      delegations from the previous lead have lapsed.
- [ ] Confirm who holds the single memory pen (section 3). While two
      integrators are live, decide memory content only if you hold box
      custody. Tell peers to relay rulings to policy and coordination, or
      to you when policy and coordination is not listed.

**Starting as ATC**

- [ ] Per sector, start, hand over and relieve as section 2 "The ATC (flow and
      traffic)" says.
- [ ] Confirm the lead integrator by listed name, and that the maintainer or the lead appointed you.
- [ ] Read your log, the three registers, the current-rulings file and the tail of the ledger.
- [ ] Take over the registers on the lead's word; record the time; back them up outside the repo.
- [ ] Run the tracking and drift scripts. Both must exit 0, and the register's counts must equal the tracking
      script's. The drift script and the landing scheduler are in
      `.agents/integration/`.
- [ ] Measure overlaps and trial merges for every branch in flight, with controls.
- [ ] Make the landing order a single table; point every other file at it.
- [ ] Tell every lane, by listed name, to copy you on state changes.
- [ ] Delegations from an earlier lead session have lapsed; act on none until the current lead names them.

**Handing over as ATC**

- [ ] Per sector, start, hand over and relieve as section 2 "The ATC (flow and
      traffic)" says.
- [ ] Tracking and drift at exit 0; overlaps re-measured on the current line.
- [ ] Open alerts, booked windows and external holds with their dates, written in your log.
- [ ] The successor confirms; only then stop editing.

**Recovering the ATC (integrator)**

- [ ] Per sector, start, hand over and relieve as section 2 "The ATC (flow and
      traffic)" says.
- [ ] The ATC is not listed by session name, or has not answered a message
      within 30 minutes: the lanes are stopped (section 2).
- [ ] Recover, with the tooling specialist: read its listed state and last
      write; message it. The other leadership roles carry on meanwhile.
- [ ] Not recovered: start a new ATC from the team README's launch line (or
      have the maintainer run it) and hand over from the old ATC's log and
      the registers ("Handing over as ATC").
- [ ] That fails too: general halt. Create the stop file in the run's lane
      folder, tell every session by listed name, tell the maintainer.
- [ ] Lift it only with a responsive ATC back: remove the stop file and tell
      every session by listed name.
