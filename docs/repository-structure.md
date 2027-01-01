# Repository Directory Strategy

Every top-level directory in this repository has **one clear, distinct purpose**.
This document is the map of those purposes and — more importantly — the rule for
**where a new file belongs**. If you cannot tell from this page where something
should go, that is a bug in the layout; fix the layout (and this page), don't
guess.

Scope: the top level and one level down where it aids placement. The internal
layout of `src/elspeth/` and `tests/` is intentionally *not* repeated here — see
the [architecture code boundaries](../ARCHITECTURE.md#code-boundaries) for the
source tree.

## Purpose categories

| Category | Directory(ies) | One-line purpose |
| --- | --- | --- |
| Product code | `src/` | The shipped `elspeth` package (the only thing in `pyproject` `packages`). See README/ARCHITECTURE for internals. |
| Type stubs | `typings/` | Local type declarations for mypy. |
| Tests | `tests/` | The test suite (unit / integration / property / e2e / performance). |
| Active documentation | `docs/` | Current, audience-facing docs. Index: [`docs/README.md`](README.md). |
| Maintainer-local documentation archive | `docs-archive/` | Ignored local preservation area for implemented plans, superseded specs, generated sidecars, and historical work product. It is not part of the public repository; git history is the public provenance record. |
| Examples | `examples/` | Runnable reference pipelines and configs for users (one folder per scenario). |
| Developer & CI automation | `scripts/` | Runnable repo automation: CI check logic, eval drivers, git hooks, audits, deploy helpers. |
| Deliverable-artifact build | `tools/` | Build pipelines that render *distributable artifacts* (currently `tools/pdf/`). |
| CI/CD & governance config | `config/`, `.github/`, `.pre-commit-config.yaml` | Declarative policy + workflow triggers + local hook bindings (see [§ CI three-way](#ci-the-three-way-split)). |
| Deployment | `deploy/`, root `Dockerfile` / `docker-compose.yaml` | How the service is shipped and run: `deploy/compose/` adds the maintained PostgreSQL Compose bundle, `deploy/aws-ecs/terraform/` contains the supported disposable ECS cold-install source, `deploy/azure-container-apps/` contains the Container Apps Bicep source, and `deploy/linux-systemd/` contains the portable native-Linux unit and environment example. The root `deploy/elspeth-web.service` is a gitignored source-checkout development unit, not repository content. |
| Internal evaluation | `evals/` | LLM/composer evaluation harness + dated run records. **Local-only (gitignored) as of 2026-06-28** — *except* `evals/__init__.py` and `evals/lib/`, which stay tracked because `tests/unit/evals/` import `evals.lib.*`, and the tracked scenario corpora `evals/composer-battery/`, `evals/composer-parity/` and `evals/composer-standard-battery/`. The dated run records and the harness directories live on contributors' machines, not in the repo. |
| Engineering notes | `notes/` | Ad-hoc engineering memos and baselines — gitignored, never tracked. Design notes that code or ADRs cite live in `docs/architecture/design-notes/`. |
| Auxiliary package | `elspeth-lints/` | The CI tier-model linter — its own Python package (own `pyproject.toml`) consumed by CI, not by `src/`. |
| Standalone service | `gateway/` | The `elspeth-llm-gateway` LLM compatibility gateway — its own Python package (own `pyproject.toml`, tests, and container image), deployed separately and never imported by `src/`. |
| Marketing / landing site | `website/` | Standalone static site (HTML/CSS/JS), built and served independently of the app frontend. |
| Design system | `design/` | The ELSPETH design system pack — tokens, guidelines, components, UI kits, and assets distilled from the app frontend so design agents can build on-brand interfaces and mocks. Reference material; never built or imported by `src/`. |
| Runtime / working data | `data/` | App working data and the system databases, the audit database among them (see [§ Working-state](#working-state-where-runtime-data-lives)). Mostly gitignored. |
| Local tool/runtime state | the gitignored dot-dirs | `.venv`, `.ruff_cache`, `.mypy_cache`, `.pytest_cache`, `.hypothesis`, `.uv-cache`, `node_modules`, `.weft`, `.codex`, `.superpowers`, `.worktrees`, `scratch/`, … — never shipped, never relied on by tracked code. One bucket; do not itemise. `.agents/` and `.claude/` are **not** in this bucket (see the note below). |
| Root metadata & manifests | root files | Governance/community docs (`LICENSE`, `GOVERNANCE.md`, `SECURITY.md`, `CODE_OF_CONDUCT.md`, `CONTRIBUTING.md`, `SUPPORT.md`), product docs (`README.md`, `ARCHITECTURE.md`, `PLUGIN.md`, `CHANGELOG.md`), and build/tooling config (`pyproject.toml`, `uv.lock`, `package*.json`, `Dockerfile`, `.pre-commit-config.yaml`, `.mcp.json.example`, dot-config). |

> Agent-instruction files (`CLAUDE.md`, `AGENTS.md`) are **tracked** in git (as
> of 2026-07-28) so that every worktree inherits the same agent context. Commit
> edits to them like any other file. `AGENTS.md` is the short, harness-neutral
> project covenant; the maintainer's own agent toolchain (issue tracker, code
> map, delegation conventions) is described in
> [`docs/maintainer/toolchain.md`](maintainer/toolchain.md) and is not required
> to contribute. The `.agents/` and `.claude/` directories are likewise partly
> tracked, not local state: `.agents/skills/` is the canonical skills tree and
> `.claude/skills/` holds tracked compatibility symlinks into it, so
> `.gitignore` ignores only the machine-local subpaths named under them.

## One level down (where it aids placement)

- **`config/`** → `cicd/` (one folder per CI policy: cells, allowlists, defaults), `mcp/` (MCP server configuration).
- **`scripts/`** → `cicd/`, `codex_lenses/`, `git-hooks/`, `red_team/`, `skill_rgr/`, `state_engine_assessment_lib/`, plus top-level utility scripts (`generate_test_data.py`, `run_mutation_testing.py`, `validate_deployment.py`, `deploy-vm.sh`, `smoke-test.sh`).
- **`tools/`** → `pdf/` (Typst/Pandoc artifact builds).
- **`evals/`** → dated run folders (`2026-05-03-composer/`, `2026-05-06-endpoint-validation/`), `composer-harness/`, `composer-rgr/`, the tracked scenario corpora `composer-battery/`, `composer-parity/` and `composer-standard-battery/`, and `lib/` (shared eval code).
- **`data/`** → `skills/` (deployment examples of the live composer skill prompt); runtime DBs live here at deploy time (gitignored).
- **`docs/`** → see its own [index](README.md); plans/specs that are implemented are removed from active docs and may be preserved by maintainers in the ignored local archive.
- **`deploy/`** → `compose/` (PostgreSQL and web Compose overlays),
  `aws-ecs/terraform/` (disposable single-replica AWS cold-install source),
  `azure-container-apps/` (Container Apps Bicep source; desktop acceptance for
  Single/sticky; runtime evidence is local PostgreSQL), and `linux-systemd/` (portable
  native-Linux service and environment example). Kubernetes remains BYO and has
  no shipped directory in this release.

## Decision rules — where does a new file go?

| You are adding… | Put it in… |
| --- | --- |
| A new CI policy / allowlist / rule config | `config/cicd/<policy>/` |
| A static analysis rule | `elspeth-lints/src/elspeth_lints/rules/` ([author guide](elspeth-lints/rule-author-guide.md)) |
| Other CI support code | `scripts/cicd/` |
| A GitHub Actions workflow | `.github/workflows/` |
| A general dev/repo automation script | `scripts/` (or the matching `scripts/<area>/`) |
| A build that renders a distributable PDF/artifact | `tools/<artifact>/` |
| A new example pipeline | `examples/<scenario>/` |
| A plan, a review or a working note | Not tracked: an ignored folder such as `notes/`. What lasts from it goes into an ADR, a contract or a guide |
| An evaluation scenario or harness change | `evals/` |
| A deployable artifact (service unit, env template) | `deploy/` |
| A throwaway working file | `scratch/` (gitignored) — **never** commit it |
| Runtime/working data the app reads or writes | `data/` (sessions/working data and the audit DB) |

The test for any folder: *would a contributor know, without asking, where to put
a new file?* Where two folders could both plausibly hold it, the boundary is
adjudicated below.

## Distinctness adjudication (overlap clusters)

These are the places where "one clear, distinct purpose" is non-obvious. Each
either has a stated boundary (✓) or a flagged problem (⚠, see
[Findings](#findings--recommended-actions)).

### CI: the three-way split

✓ Distinct by *axis*:

- `.github/workflows/` — **when** CI runs (triggers, job orchestration).
- `config/cicd/` — **what** is enforced (declarative policy cells, allowlists, defaults).
- `elspeth-lints/` — source analysis rules and their runner.
- `scripts/cicd/` — other CI support code.

### scripts/ vs tools/

✓ `scripts/` = automation run *during development/CI*; `tools/` = build pipelines
that produce *distributable artifacts*. A helper that emits a deliverable PDF is a
tool; a helper that lints, tests, deploys, or generates fixtures is a script.

### PDF pipeline

✓ `tools/pdf/` builds the **architecture presentation pack**
(`build-arch-pack.sh`). Distributable artifact builders belong under `tools/`.

### Deployment spread

✓ Distinct by *target*: `deploy/compose/` = maintained database/web overlays;
`deploy/aws-ecs/terraform/` = maintained disposable AWS ECS infrastructure;
`deploy/azure-container-apps/` = Container Apps Bicep source (desktop acceptance
for Single/sticky; no live cloud acceptance claimed);
`deploy/linux-systemd/` = portable host
service and environment example; root `Dockerfile`/`docker-compose.yaml` =
container image and CLI-oriented base;
`scripts/deploy-vm.sh` + `validate_deployment.py` = automation that drives a
deploy.

### Working-state: where runtime data lives

✓ Distinct by *role*, all under `data/`: `data/sessions.db` and `data/auth.db` =
app/session working data (with `data/skills/` examples); the Landscape audit
database is `data/runs/audit.db` for the web service (`web/config.py`) and, for
ad-hoc CLI runs, the `sqlite:///./data/audit.db` default in `core/config.py`.
The Landscape MCP server opens an existing database selected by `--database`,
`ELSPETH_DATABASE_URL` or discovery, in that order. There is no top-level `state/`
directory. Scratch is settled by `.gitignore`: `.scratch/` is the canonical
composer-MCP scratch dir (kept via `.gitkeep`), `scratch/` is the ignored
duplicate. `.elspeth/rotations.log` is deliberately force-tracked as a tier-model
rotation audit trail.

### prompts overlap

✓ Resolved — the root `prompts/` one-off was archived 2026-06-28; agent prompts
that must live in-tree belong under a single, named home, not a second top-level
`prompts/`.

## Findings & recommended actions

Genuine *purpose* problems only — overlap, cruft, or ambiguity. Folders that are
merely internal (e.g. `evals/`, `notes/`) are **not** flagged: "internal eval
harness" and "engineering notes" are clear, distinct purposes.

| # | Issue | Resolution (2026-06-28) |
| --- | --- | --- |
| 1 | Root `prompts/` (1 file) overlaps the archived `docs/prompts/` | **Done** — removed from active tracked docs after preservation in git history / maintainer-local archive (no inbound refs) |
| 2 | `.scratch/` vs `scratch/` looked duplicated | **No change** — `.gitignore` documents `.scratch/` as the canonical composer-MCP scratch dir and `scratch/` as the ignored duplicate; already resolved |
| 3 | `.benchmarks/` (root) empty and **not** gitignored | **Done** — deleted and added `/.benchmarks/` to `.gitignore` |
| 4 | `.elspeth/rotations.log` under version control | **No change** — deliberately force-tracked (`!.elspeth/rotations.log`) as a tier-model rotation audit trail |
| 5 | `tools/pdf/` briefing/walkthrough builders tied to archived 2026-05-03 evidence | **Done** — archived the two builders + their metadata; `build-arch-pack.sh` and shared infra retained |
| 6 | `data/` vs `state/` runtime split not self-evident | **Done** — the CLI Landscape default moved under `data/` (`core/config.py`), retiring `state/`; there is no split left to adjudicate |

Not flagged (clear, distinct purpose): `src/`, `tests/`, `docs/`,
`examples/`, `scripts/`, `tools/`, `config/`, `.github/`, `deploy/`,
`evals/`, `notes/`, `elspeth-lints/`, `website/`.
