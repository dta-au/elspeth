# Maintainer toolchain

Contributors share GitHub Issues and repository development configuration.
Personal editors, agent harnesses, and locally installed binaries remain optional.
The project covenant is [AGENTS.md](../../AGENTS.md); tooling decisions are
recorded in [ADR-043](../architecture/adr/043-project-tooling.md).

## Shared work tracking and source navigation

Use GitHub Issues for current work and link the relevant pull request and
verification results. Resolve the repository and issue number before writing;
legacy `elspeth-*` identifiers refer to the archived backlog, not GitHub numbers.
The maintainer will triage and upload that backlog separately. Automated reviews
retain local findings for review instead of publishing untriaged issues.

Use source inspection, `rg`, language navigation, and Git history to find code
and verify callers. No project-local code-index service is required.

Integration runs as the [integration book](integration-book.md) describes: one
integration monitor, one branch lead for each release line, and temporary
agents for building and reviewing. Two helpers for it are in
[`.agents/integration/`](../../.agents/integration/README.md).

## Standing authorization: skills, subagents and workflows

This is the maintainer's grant to their own agents.

**Skills, subagents, nested subagents and multi-agent workflows may be used
without asking**, in the shape that the work needs. The grant includes the
Workflow tool: this paragraph is the explicit request that the tool asks for,
for every session and agent. Say up the chain what is delegated, why, and which
files it touches.

Independent agents are worth their cost where independence carries weight: an
adversarial review, a red and green cross-check, a search from several angles.
A handful of tool calls needs no agent.

The grant covers the shape of the work, not its amount. These set the limits:

- the scope of the release and the limits for packages and worktrees
  ([integration book](integration-book.md), section 3);
- the order that the branch lead sets: finish what is in flight before
  starting something new;
- the shared machine (section 9);
- the session's "Dynamic workflow size" setting, which only the maintainer
  changes. If a task needs more than it allows, say so;
- every safety rule in AGENTS.md, including the [O1] custody rule for the judge
  key and the rules for shared checkouts.

When choosing how to work, code quality comes first, then elapsed time, then
cost.

## Judge-signature seam: how the maintainer's agents use it

The seam itself is product and is specified in `AGENTS.md` and
[the judge-signature workflow](../../.agents/skills/judge-signature-workflow/SKILL.md). The
maintainer's convention on top of it: judging — including the final signature
verdict — runs on the Codex CLI harness with read-only tool access
(`--judge-transport codex-cli --judge-tools readonly`), so the judge explores
the tree before ruling. The legacy `agent` transport is accepted with
read-only tools but is not the normal signing path. The `judge-signature-workflow`
skill carries the step-by-step procedure.
