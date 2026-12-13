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
| `atc.md` | ATC: flow and traffic (registers, landing order, runway windows, alerts) |
| `architect.md` | Architect: policy and technical specialist |
| `policy-and-coordination.md` | Policy and Coordination: records, policy upkeep and executive support |
| `tooling-specialist.md` | Integration tooling specialist: keeps the integration tooling fit for purpose |
| `lane-worker.md` | Lane worker: builds one package at a time for the lead (not a leadership role) |

Rules for these files:

- They are public, tracked text: no session, lane, deployment or user names,
  no home paths and no unfixed security weakness (integration book,
  section 10).
- They state the role, not a run's state. Live facts (shas, package ids,
  open questions) belong in the run's lane folder, never here.
- Where a file and the integration book disagree, the book wins; fix the file.

## Standing up a run

Start each session in its own terminal, from the repository root. Start command and control first (the lead integrator and the ATC), then the other two leadership roles, then the lanes once the lead and the ATC are answering. A lane that cannot identify a responsive lead and ATC stops (`lane-worker.md`); the leadership roles keep working, since their scope cannot land a branch.

```bash
cd "$(git rev-parse --show-toplevel)"
P=docs/maintainer/integration-team

# The four leadership sessions (the lead and the ATC are command and control; only lanes stop without them)
claude -n "Integration Lead" --remote-control "Integration Lead" --append-system-prompt-file "$P/lead-integrator.md"
claude -n "ATC"              --remote-control "ATC"              --append-system-prompt-file "$P/atc.md"
claude -n "Architect"        --remote-control "Architect"        --append-system-prompt-file "$P/architect.md"
claude -n "Policy and Coordination" --remote-control "Policy and Coordination" --append-system-prompt-file "$P/policy-and-coordination.md"

# Optional: the integration tooling specialist
claude -n "Tooling"          --remote-control "Tooling"          --append-system-prompt-file "$P/tooling-specialist.md"

# Two lanes
claude -n "Lane A"           --remote-control "Lane A"           --append-system-prompt-file "$P/lane-worker.md"
claude -n "Lane B"           --remote-control "Lane B"           --append-system-prompt-file "$P/lane-worker.md"
```

- Give each session a distinct name: sessions address each other by listed name, so two sessions with one name are ambiguous.
- To give a role an updated file and keep its history, resume it with the flag (`claude --resume <id> --append-system-prompt-file …`) and then run `/compact` in it. Resume alone keeps the role text the session was first launched with; the new file takes effect at the next compaction (both measured). To check which text a session carries, ask it to quote a line from the file without using a tool, and trust the answer only if it has not read the file in that conversation. Use `--append-system-prompt-file`: `--append-system-prompt` takes text, so given a path it appends the path itself and none of the role (measured).

### Hot or warm start

On a warm or hot start the state of the tooling is unknown too, so each lane is unpacked before it resumes. There is no script for this. The operator restarts the lead integrator and the ATC first, by hand, with the launch lines above. Then lanes come back **one at a time**. The lead and the ATC unpack each one before it does anything: its RESUME note, worktree state, uncommitted work, any still-running or orphaned jobs, register rows, and the state of the tooling.

The most frequent case is expected to be about half the team lost to the kernel's out-of-memory killer during a test run. Recovering from it is forensic. Work through this checklist **read-only**. Anything that deletes, kills or resets goes through justify-and-concur (integration book, section 8).

**Forensic checklist (after an out-of-memory loss)**

- [ ] **The kernel's record:** `journalctl -k --since "<time>"` (or `dmesg -T`), searched for "Out of memory" and "Killed process". Note which processes died, their pids and when.
- [ ] **Which sessions are still listed:** `claude agents --json`. A role missing from it is gone. A listed one may still be mid-turn.
- [ ] **Runners and test workers left behind:** `ps -eo pid,ppid,etimes,stat,args` for the runner and for pytest and its workers.
  - Parent pid 1 means detached or orphaned: the owning lane's RESUME note lists its detached jobs; one not listed is an orphan. State `Z` means dead and not yet reaped; `D` may only be waiting on I/O, so check again before judging.
  - Do not kill them on sight.
- [ ] **Runner slots and locks:** which slot locks are held, and by which pid. A lock held by a dead pid is stale but is still evidence.
- [ ] **Missing `.exit` files:** a run log with no `.exit` file means the run is still running or was killed. Check its pid before judging, and never cite a killed run as red or green.
- [ ] **Temp and disk:** half-written basetemps under `~/.pt/<session>/<lane>`, and `df -h` on the home and temp filesystems. A red caused by a full disk is not a result either.
- [ ] **Each worktree:** `git -C <worktree> status --short`, HEAD against the register's tip, and uncommitted work. Keep uncommitted work until its owner or the lead decides.
- [ ] **Registers against git:** during unpacking, the scheduler's `--check` only. A normal run happens only after the unpacking is written down, because it rewrites the reports. Read STALE-TIP, ABSENT and DRIFT from that run.
- [ ] **What each lane was doing:** its last RESUME note against its last ledger and intake lines. The gap between the two is the work in flight.

Bring a lane back only when its unpacking is written down, and brief it from that record.
