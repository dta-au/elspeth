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
| `coordination-and-support.md` | Coordination and support: records and executive support |
| `tooling-specialist.md` | Integration tooling specialist: keeps the integration tooling fit for purpose |

Rules for these files:

- They are public, tracked text: no session, lane, deployment or user names,
  no home paths and no unfixed security weakness (integration book,
  section 10).
- They state the role, not a run's state. Live facts (shas, package ids,
  open questions) belong in the run's lane folder, never here.
- Where a file and the integration book disagree, the book wins; fix the file.
