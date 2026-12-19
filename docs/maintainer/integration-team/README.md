# Integration team job descriptions

System-prompt addenda for the roles of the integration leadership team. Each
role session is started with its file appended to the system prompt
(`claude --append-system-prompt-file docs/maintainer/integration-team/<role>.md`). The integration book (`../integration-book.md`, section 2) defines
the roles and how they divide decisions; these files are the working brief
each role starts from.

One file per role:

| File | Role |
|---|---|
| `lead-integrator.md` | Lead integrator: integration and strategic lead |
| `atc.md` | ATC, Ground and Tower: the registers, the landing order and the line after each landing |
| `atc-departures.md` | ATC, Departures: test slots, run starts, the box limits and run results |
| `architect.md` | Architect: policy and technical specialist |
| `policy-and-coordination.md` | Policy and Coordination: records, policy upkeep and executive support |
| `tooling-specialist.md` | Integration tooling specialist: keeps the integration tooling fit for purpose |
| `steward.md` | Steward: the lanes' tactical decisions, under the lead's delegation |
| `reviewer.md` | Reviewer: independent second checks and the monitoring sweep |
| `lane-worker.md` | Lane worker: builds one package at a time for the lead (not a leadership role) |

Rules for these files:

- They are public, tracked text: no session, lane, deployment or user names,
  no home paths and no unfixed security weakness (integration book,
  section 10).
- They state the role, not a run's state. Live facts (shas, package ids,
  open questions) belong in the run's lane folder, never here.
- Where a file and the integration book disagree, the book wins; fix the file.
- Where the run's current-rulings file and the book differ, the newer ruling governs, but an [I] never overrides an [M]: ask the lead.

## Standing up a run

Start each session in its own terminal. In every terminal, paste the setup block first: it copies each role file from the integration line into a private folder and defines the startup prompts, and repeating the copy is harmless. Then paste that terminal's launch line. Start the lead and the two ATCs first. Add the architect and policy and coordination as section 2 of the integration book sets out, and add the tooling specialist when needed. Start lanes once the lead and the ATCs are answering. A lane that cannot identify a responsive lead and ATCs stops (`lane-worker.md`). See section 2 for what the leadership roles do during an absence. The commands below show an example team.

```bash
# Setup block: paste in every terminal
cd "$(git rev-parse --show-toplevel)"
P=docs/maintainer/integration-team
L=$(git config elspeth.integrationBranch)   # the integration line, set by the lead
R=~/.pt/roles; mkdir -p "$R"
if [ -n "$L" ]; then
  for f in lead-integrator atc atc-departures architect policy-and-coordination tooling-specialist steward reviewer lane-worker; do
    git show "$L:$P/$f.md" > "$R/$f.md" || echo "FAILED: $f.md not read from $L"
  done
  git show "$L:docs/maintainer/integration-book.md" > "$R/integration-book.md" || echo "FAILED: integration-book.md not read from $L"
else
  echo "STOP: no integration line is set (git config elspeth.integrationBranch <line>)"
fi
START='Cold start. 1) Without reading any file, quote the first bullet of your role text from your system prompt. If you cannot, tell the operator ADDENDUM MISSING and stop. 2) List the agents. If another session has your listed name, tell the operator DUPLICATE NAME and stop. 3) Read only the start of the integration book, ~/.pt/roles/integration-book.md (the setup block copies it from the line): from the top to the "## 2." heading, which holds its short version and section index. Do not read the whole book. Before each later step, read the section the index names for that step. 4) Find the sessions listed as "Integration Lead", "ATC" and "Departures". 5) A lane registers with the ATC by message. 6) Send "READY <your listed name>" to "Integration Lead". Then stand by: build nothing, start no runs and edit nothing until the lead briefs you.'
LEAD='Cold start. 1) Without reading any file, quote the first bullet of your role text from your system prompt. If you cannot, tell the operator ADDENDUM MISSING and stop. 2) List the agents. If another session has your listed name, tell the operator DUPLICATE NAME and stop. 3) Read only the start of the integration book, ~/.pt/roles/integration-book.md (the setup block copies it from the line): from the top to the "## 2." heading, which holds its short version and section index. Do not read the whole book. Before each later step, read the section the index names for that step. 4) Expect "READY" from every session the operator started (in the example team: ATC, Departures, Architect, Policy and Coordination, Lane A, Lane B and, if started, Tooling). A role with no READY after 15 minutes did not start: check the list of agents and tell the operator which one. 5) Then stand by for direction from the maintainer.'

# Start command and control first. Add the architect and policy and coordination as needed.
claude -n "Integration Lead" --remote-control "Integration Lead" --append-system-prompt-file "$R/lead-integrator.md" "Your listed name is Integration Lead. $LEAD"
claude -n "ATC" --remote-control "ATC" --append-system-prompt-file "$R/atc.md" "Your listed name is ATC. $START"
claude -n "Departures" --remote-control "Departures" --append-system-prompt-file "$R/atc-departures.md" "Your listed name is Departures. $START"
claude -n "Architect" --remote-control "Architect" --append-system-prompt-file "$R/architect.md" "Your listed name is Architect. $START"
claude -n "Policy and Coordination" --remote-control "Policy and Coordination" --append-system-prompt-file "$R/policy-and-coordination.md" "Your listed name is Policy and Coordination. $START"

# Optional: the integration tooling specialist
claude -n "Tooling" --remote-control "Tooling" --append-system-prompt-file "$R/tooling-specialist.md" "Your listed name is Tooling. $START"

# The reviewer: independent second checks and the monitoring sweep
claude -n "Reviewer" --remote-control "Reviewer" --append-system-prompt-file "$R/reviewer.md" "Your listed name is Reviewer. $START"

# Optional: the steward, when the lead delegates the lanes' tactical decisions
claude -n "Steward" --remote-control "Steward" --append-system-prompt-file "$R/steward.md" "Your listed name is Steward. $START"

# Two lanes
claude -n "Lane A" --remote-control "Lane A" --append-system-prompt-file "$R/lane-worker.md" "Your listed name is Lane A. $START"
claude -n "Lane B" --remote-control "Lane B" --append-system-prompt-file "$R/lane-worker.md" "Your listed name is Lane B. $START"
```

- The role files and the integration book come from the integration line, not from the checkout you start in, so every session runs the role text the line carries. They are copied at launch; a role file that changes on the line reaches a running session only by the resume step below. To give sessions a newer book, run the setup block again.
- Give each session a distinct name: sessions address each other by listed name, so two sessions with one name are ambiguous. Step 2 of the startup prompt checks for this.
- To restart a session and keep its history, run the setup block, then resume it with the same names and the role file: `claude --resume <id> -n "<listed name>" --remote-control "<listed name>" --append-system-prompt-file "$R/<role>.md"`. Without `-n` and `--remote-control` the session shows an automatic name rather than its role name. To give a role an updated file, resume it this way and then run `/compact` in it. Resume alone keeps the role text the session was first launched with; the new file takes effect at the next compaction (both measured). To check which text a session carries, ask it to quote a line from the file without using a tool, and trust the answer only if it has not read the file in that conversation. Use `--append-system-prompt-file`: `--append-system-prompt` takes text, so given a path it appends the path itself and none of the role (measured).

### Hot or warm start

On a warm or hot start the state of the tooling is unknown too, so each lane is unpacked before it resumes. There is no script for this. The operator restarts the lead integrator and the ATCs first, by hand, with the launch lines above. Then lanes come back **one at a time**. The lead and the ATCs unpack each one before it does anything: its RESUME note, worktree state, uncommitted work, any still-running or orphaned jobs, register rows, and the state of the tooling.

The most frequent case is expected to be about half the team lost to the kernel's out-of-memory killer during a test run. Recovering from it is forensic. Work through this checklist **read-only**. Anything that deletes, kills or resets goes through justify-and-concur (integration book, section 8).

**Quick pass, read-only, in order** (each is also a checklist item below):

1. `journalctl -k --since "<time>"`: what the kernel killed, and when.
2. `claude agents --json`: which sessions are still listed.
3. `run-inflight.sh --all`, in the run's lane folder: every runner call in flight, LIVE or STALE.
4. `scripts/worktree-cleanup.sh` without `--execute`, from the integration line's worktree: every worktree classified (dirty, unmerged, landed); it changes nothing.
5. The scheduler's `--check`: the registers parse.

**Forensic checklist (after an out-of-memory loss)**

- [ ] **The kernel's record:** `journalctl -k --since "<time>"` (or `dmesg -T`), searched for "Out of memory" and "Killed process". Note which processes died, their pids and when.
- [ ] **Which sessions are still listed:** `claude agents --json`. A role missing from it is gone. A listed one may still be mid-turn.
- [ ] **Runners and test workers left behind:** `ps -eo pid,ppid,etimes,stat,args` for the runner and for pytest and its workers.
  - Parent pid 1 means detached or orphaned: the owning lane's RESUME note lists its detached jobs; one not listed is an orphan. State `Z` means dead and not yet reaped; `D` may only be waiting on I/O, so check again before judging.
  - Do not kill them on sight.
- [ ] **Runner calls in flight:** `run-inflight.sh --all` in the run's lane folder lists each runner call as LIVE, or STALE (its process is gone: killed, or ended without cleanup). A STALE call's log is not a result: never cite it as red or green. The runner's lock is a kernel `flock`, released when its holder dies, so it cannot go stale. A log that is not a runner call has no `.exit` by design; ask its owner.
- [ ] **Temp and disk:** half-written basetemps under `~/.pt/<session>/<lane>`, and `df -h` on the home and temp filesystems. A red caused by a full disk is not a result either.
- [ ] **Each worktree:** for each path in `git worktree list --porcelain` (a plain directory under the worktrees folder is not a worktree: `git -C` there reads the main checkout), `git --no-optional-locks -C <worktree> status --short`, HEAD against the register's tip, and uncommitted work. Keep uncommitted work until its owner or the lead decides.
- [ ] **Registers against git:** during unpacking, the scheduler's `--check` only. A normal run happens only after the unpacking is written down, because it rewrites the reports. Read STALE-TIP, ABSENT and DRIFT from that run.
- [ ] **What each lane was doing:** its last RESUME note against its last ledger and intake lines. The gap between the two is the work in flight.

Bring a lane back only when its unpacking is written down, and brief it from that record.
