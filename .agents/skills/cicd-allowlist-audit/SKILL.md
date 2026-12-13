---
name: cicd-allowlist-audit
description: >
  End-to-end audit of all CI/CD enforcement gates and their allowlists — separates
  load-bearing exemptions (Tier 3 boundaries, Tier 1 offensive guards, deliberate
  I/O fault-isolation) from fixable debt (stale FPs, deferred refactors, rationalized
  defensive code, ticket-tagged temporary exemptions left permanent). Use periodically
  (every 4–8 weeks) or whenever the allowlist has grown noticeably between
  measurements. Don't trust author justifications — dispatch independent SME agents
  to verify them against actual code.
---

# CI/CD Allowlist Audit

ELSPETH ships ~14 CI/CD enforcement gates plus mypy/ruff. Most have allowlists for
deliberate exceptions. Without periodic audit those allowlists grow monotonically:
new code lands new exemptions, but nobody re-questions whether each exemption is
still load-bearing. This skill runs the audit.

> **CRITICAL:** Author justifications in the allowlist are self-attestations that
> have never been independently reviewed. They tend to crystallize as load-bearing
> because nobody re-questions them. The audit's value comes from **independent SME
> agent review of the code** against the claimed justification, not from reading
> the justification.

## When to run

- Routine: every 4–8 weeks (set a calendar entry, or fire from a periodic skill).
- Triggered: when `enforce_tier_model` allowlist crosses a +25% growth threshold
  vs prior baseline.
- Triggered: when expiry-bearing entries approach their expiry window.
- Triggered: before a major release, to size and triage allowlist debt.
- Triggered: when the override-rate gate (C3, below) fails — reaudit the
  override-heavy directories before considering an ADR to relax the threshold.

## The cicd-judge gate (allowlist write path)

As of the cicd-judge merge (RC5.2, 2026-05-30 — merge `fd4830b42`), new
`enforce_tier_model` allowlist entries are no longer hand-written. A proposed
suppression passes through an Opus **judge** that decides whether the
defensive-pattern finding is an *honest* trust boundary (legitimately exempt)
or *debt* (defensive code that should be fixed). The judge's verdict, rationale,
the source binding (AST path + a fingerprint), and an HMAC signature are
written into the entry. The forward binding primitive is the v2
`scope_fingerprint` (the enclosing-scope AST fingerprint, signature prefix
`hmac-sha256:v2:`) minted by the staged signing workflow; the legacy v1
`file_fingerprint` (whole-file hash, prefix `hmac-sha256:v1:`) is still live for
already-signed entries and is migrated through a staged repair.

This reframes what the audit audits:

- **Pre-judge entries** (no `judge_recorded_at`) are the old self-attestations —
  the "don't trust the reason, read the code" rule above applies in full.
- **Judge-era entries** carry an independent verdict, but a verdict can **decay**
  as the underlying code changes out from under it. The audit's job for these is
  decay detection (`reaudit`), not re-justification.

Agents use the key-free `mcp__elspeth-judge__*` staging tools. Operators use
the `elspeth-lints` CLI in a key-bearing shell. The judge-signature workflow is
the authoritative command and recovery reference; the table below is only an
orientation to the current seam.

### Subcommands

| Subcommand | Role | Writes to allowlist? |
| ---------- | ---- | -------------------- |
| `stage_scan` (MCP) | Key-free survey into `drift_repair`, `rotation`, `stale_delete`, and `new_judgment` actions. | No — staged bundle only |
| `verify_signatures` (MCP) | Read-only shape diagnosis without the HMAC key. | No |
| `stage_preview` / `stage_status` (MCP) | Optional non-authoritative preview and paste-ready operator handoff. | No |
| `sign-bundle` (CLI) | Operator-only transactional firing after re-verifying the live tree. | Yes — only after complete success |
| `audit-verdict` | Human post-review of a judge-**ACCEPTED** entry — confirm or reverse the judge. | Yes — review block |
| `reaudit` | Re-run the judge across existing entries to detect decay. **Read-only on YAML**; use the normal `codex-cli` + `readonly` policy. | No |
| `stage_rekey` (MCP) / `rekey` (CLI) | Key-free rekey worklist followed by an operator-only signature-key rotation. | MCP: no; CLI: signatures only |
| `check-judge-coverage` (C1) | CI gate: every new entry must carry signed judge metadata (pre-judge entries grandfathered, rotation-stable). | No |
| `check-override-rate` (C3) | CI gate: rolling-30d operator-override rate must stay under `--max-rate` (workflow-pinned 0.10). | No |
| `check-judge-quality` (VAL) | Operator opt-in CLI validation: judge accuracy on a labelled corpus ≥ 0.90 (regression tripwire, not a guarantee). Makes paid calls; never an automatic CI gate. | No |
| `check-rotation-audit` | CI gate: fingerprint rotations match the `.elspeth/rotations.log` manifest. | No |

### HMAC key custody — the load-bearing rule

The signature uses a **symmetric** key (`ELSPETH_JUDGE_METADATA_HMAC_KEY`). Any
key holder can forge a valid `ACCEPTED` verdict, so the gate's whole security is
custody: **the key is operator-only and MUST NOT be in any agent environment.**
Agents inspect and stage key-free work through `mcp__elspeth-judge__*`; only an
operator-held environment fires the bundle. Never request, read, or pass the
key, and never hand-edit signed YAML.

### Signed-entry repair workflow

Before any allowlist churn, call `mcp__elspeth-judge__verify_signatures`, then
call `mcp__elspeth-judge__stage_scan`. The staged bundle classifies changes into
`drift_repair`, `rotation`, `stale_delete`, and `new_judgment` lanes. Optionally
call `mcp__elspeth-judge__stage_preview`, then call
`mcp__elspeth-judge__stage_status` for the paste-ready operator handoff.

```bash
REPO_ROOT=$(git rev-parse --show-toplevel)
cd "$REPO_ROOT"
PYTHONPATH="$REPO_ROOT/elspeth-lints/src" \
  .venv/bin/python -m elspeth_lints.core.cli \
  sign-bundle <bundle.json> --owner <operator-id> \
  --judge-transport codex-cli --judge-tools readonly --dry-run
```

The command is for the operator's key-bearing shell, not the agent. It
re-derives every binding from the live tree and aborts before any write on
staleness. Agents stop at the staged bundle.

Classify staged actions without touching YAML:

- `NO_MATCHING_FINDING`: after confirming the finding is gone, keep the
  corresponding `stale_delete` action in the staged bundle. Never delete the
  signed row manually.
- `SCOPE_BINDING_DRIFT`: the same finding key still exists, but the enclosing
  scope changed. Keep the emitted `drift_repair` action; do not hand-edit
  metadata.
- `AST_PATH_BINDING_DRIFT` with `repair_key`: the live finding moved to a new
  fingerprint. Preserve the staged repair and any paired stale deletion; the
  operator transaction applies them coherently.

After operator signing, re-run `mcp__elspeth-judge__verify_signatures`; only
continue when no drift/no-match rows remain. Then run the actual trust-tier gate:

```bash
REPO_ROOT=$(git rev-parse --show-toplevel)
cd "$REPO_ROOT"
ELSPETH_JUDGE_METADATA_SIGNATURE_VERIFY_MODE=shape-only-when-key-missing \
  PYTHONPATH="$REPO_ROOT/elspeth-lints/src" \
  .venv/bin/python -m elspeth_lints.core.cli \
  check --rules trust_tier.tier_model --root src/elspeth
```

Do not commit backup files created during operator repair, such as temporary
`*.bak-*` copies, unless the user explicitly asks for them.

### Judging transport and staged entry creation

The normal transport is the Codex CLI harness with path-confined read-only
tools: `--judge-transport codex-cli --judge-tools readonly`. The judge never
receives the HMAC key, override tokens, provider keys, or cloud credentials.
New findings enter the `new_judgment` lane through `stage_scan`; agents do not
invoke a direct signing command or add a row to `allow_hits`.

### `reaudit` — decay sweeps (the audit's main judge-era tool)

Re-judges existing entries and reports which verdicts no longer hold. **This is
the read-only sweep to run as part of an audit** (it never edits YAML). Key
flags: `--limit N` / `--max-calls N` (the ~700-entry corpus must NOT be
re-judged in one pass — `--max-calls` is a spend guard that leaves the sweep
resumable), `--since` (skip entries judged recently), `--include-pre-judge` (off
by default; the pre-judge set is large), `--format markdown --output <path>`
(most triage-readable), and
`--judge-transport codex-cli --judge-tools readonly`. Crash recovery: a fresh
run prints a `run_id`; resume a
killed sweep with `--resume <run_id>`, or render its partial report with
`--render-incomplete <run_id>` (sidecar at
`<allowlist-dir>/.reaudit-state/<run_id>.jsonl`). Feed decayed verdicts into
Stage 5 as fixable subtickets.

### `audit-verdict` — reverse a bad ACCEPT

When a `reaudit` (or SME review) shows the judge wrongly accepted an entry, an
operator attaches a post-review verdict with `--key <exact allow_hits key>`,
`--verdict <choice>` (see `audit-verdict --help` for the enum), `--reviewer`,
and `--rationale`. This records the human reversal in the audit trail without
silently deleting the entry.

### Automatic CI and operator opt-in validation

`.github/workflows/enforce-allowlist-judge-gates.yaml` runs deterministic C3
and its `judge-gates-success` summary. The workflow is advisory, outside branch
protection, and receives no provider credential. C1 remains intentionally
unwired until all covered allowlist shapes can acquire judge metadata. Fork
pull requests cannot execute on the trusted runners or receive a green summary.
A C3 failure is an audit trigger (see "When to run"). Live VAL validation is
operator opt-in through the CLI; consult `config/cicd/judge-quality-corpus/README.md`
and obtain authorization from the provider credential owner before making calls.

## Method (5 stages)

### Stage 1 — Verify local gates

Every gate except the keyless trust-tier lint must pass locally. The keyless
lint can exit 1 with known findings. Record its baseline finding corpus and
compare it with the corpus after changes.

```bash
REPO_ROOT=$(git rev-parse --show-toplevel)
cd "$REPO_ROOT"
export PYTHONPATH="$REPO_ROOT/src:$REPO_ROOT/elspeth-lints/src"
ELSPETH_JUDGE_METADATA_SIGNATURE_VERIFY_MODE=shape-only-when-key-missing \
  .venv/bin/python -m elspeth_lints.core.cli check --rules all --root src/elspeth
# Use the same base CI uses for branch pushes.
.venv/bin/python -m scripts.check_contracts --census-base "$(git merge-base HEAD refs/remotes/origin/main)"
.venv/bin/pytest tests/
.venv/bin/python -m mypy src/elspeth
.venv/bin/python -m ruff check src/ tests/ scripts/ examples/
.venv/bin/python -m ruff format --check src/ tests/ scripts/ examples/
```

If any other gate fails, **stop** and resolve it before continuing the audit.

### Stage 2 — Aggregate allowlist corpus

Run the aggregation script to count entries per gate, per rule, per owner, per
expiry status. Use this Python (drop into a Bash heredoc):

```python
import yaml, glob, collections, datetime
from pathlib import Path

today = datetime.date.today()

def scan_dir(dirpath):
    out = {"allow_hits": 0, "per_file_rules": 0,
           "by_rule": collections.Counter(), "owners": collections.Counter(),
           "expired": [], "near_expiry": [],
           "expiry_status": collections.Counter()}
    for f in sorted(glob.glob(f"{dirpath}/*.yaml")):
        name = Path(f).name
        if name.startswith("_") or name == "__init__.yaml":
            continue
        d = yaml.safe_load(open(f)) or {}
        for e in (d.get("allow_hits", []) or []):
            out["allow_hits"] += 1
            parts = e.get("key", "").split(":")
            if len(parts) >= 2:
                out["by_rule"][parts[1]] += 1
            out["owners"][e.get("owner") or "(none)"] += 1
            _classify_expiry(e.get("expires"), name, e.get("key", "?"), out, today)
        for e in (d.get("per_file_rules", []) or []):
            out["per_file_rules"] += 1
            for r in (e.get("rules") or []):
                out["by_rule"][r] += 1
            _classify_expiry(e.get("expires"), name, e.get("pattern", "?"), out, today)
    return out

def _classify_expiry(exp, name, key, out, today):
    if exp is None:
        out["expiry_status"]["permanent"] += 1
        return
    try:
        d = datetime.date.fromisoformat(str(exp))
        if d < today:
            out["expired"].append((name, key, str(d)))
            out["expiry_status"]["EXPIRED"] += 1
        elif (d - today).days < 30:
            out["near_expiry"].append((name, key, str(d)))
            out["expiry_status"]["<30d"] += 1
        else:
            out["expiry_status"][">=30d"] += 1
    except ValueError:
        out["expiry_status"]["unparseable"] += 1

GATES = [
    "enforce_tier_model", "enforce_freeze_guards", "enforce_audit_evidence_nominal",
    "enforce_tier_1_decoration", "enforce_component_type", "enforce_guard_symmetry",
    "enforce_gve_attribution", "enforce_composer_catch_order",
    "enforce_composer_exception_channel", "enforce_contract_manifest",
    "enforce_options_metadata", "enforce_frozen_annotations",
]
for g in GATES:
    r = scan_dir(f"config/cicd/{g}")
    print(f"{g}: ah={r['allow_hits']} pfr={r['per_file_rules']} "
          f"expired={len(r['expired'])} near={len(r['near_expiry'])} "
          f"rules={dict(r['by_rule'])} owners={dict(r['owners'])}")
```

Record the totals for each gate and compare to the prior audit baseline (see
`docs/audit/`). Calculate the growth rate. If `enforce_tier_model` allow_hits
have grown > 25%, that's a structural finding on its own.

### Stage 3 — Identify suspect categories

For `enforce_tier_model` (always the dominant gate), categorize:

**Always load-bearing (do not review):**
- Owners starting with `web-` AND rule R5 — Tier 3 HTTP/YAML boundary validators
- Owner `architecture` AND rule R5 AND path under `contracts/*` AND function name
  in `__post_init__` — Tier 1 offensive guards (institutional pattern)
- Owner `infrastructure` AND rule R1 AND `os.environ.get` in the code — env var
  reads at the Tier 3 boundary (the OS is external)
- Owner `composer-audit`, `composer-guided`, `composer-walker`,
  `composer-cache-markers` — LLM tool-call protocol boundary (Tier 3)
- Owners `web-secrets`, `web-blobs`, `web-catalog`, `web-middleware`,
  `web-validation` — Tier 3 data ingestion
- L1 entries with a tracked refactor follow-up

**Always suspect (queue for SME review):**
- Owner is empty / `-` / `(none)` — missing attribution
- Owner contains an issue reference — temporary
  exemption that may have outlived its ticket
- Owner is `bugfix` — generic spot-fix label, often masks deferred refactor
- Owner is `feature` — review whether the pattern is repeated across many
  call sites (refactor opportunity)
- Owner is `refactor` — single-entry "same pattern as X" justifications cargo-cult
- Reason contains the literal text "false positive" — should fix the rule, not exempt
- Reason describes a fingerprint-rotation event ("FP rotated during merge…") rather
  than the actual justification — original justification was lost
- Reason is shorter than 40 characters — insufficient context
- `expires: null` AND owner is `bugfix`/`feature`/`refactor` — temporary owners
  with permanent waivers

### Stage 4 — Dispatch independent SME agents

For each suspect category, dispatch an SME agent **with anchor points already
located**. Don't ask the agent to guess where the code lives.

Agent matrix (run in parallel):

| Category                                         | Agent                                                 |
| ------------------------------------------------ | ----------------------------------------------------- |
| Rule false-positive candidates (e.g. httpx FP)   | `axiom-static-analysis-engineering:false-positive-analyst` |
| R4/R6 broad-catch / silent-swallow suppressions  | `pr-review-toolkit:silent-failure-hunter`             |
| Repeated patterns (refactor candidates)          | `axiom-python-engineering:refactoring-architect`      |
| `bugfix`/`architecture` justification spot-check | `axiom-python-engineering:python-code-reviewer`       |
| Trust-boundary classification questions          | `tier-model-deep-dive` skill + manual                 |

Agent prompt template (the agent must read the actual code, not the reason):

```
You are reviewing CI suppression justifications in ELSPETH.

CONTEXT: Each suppressed finding has a `reason:` field written by the author.
You verify whether that reason holds up by reading the code at the cited
location. Don't trust the reason at face value.

For each entry below:
1. Read the cited file at the cited function.
2. Find the specific line the rule flagged.
3. Apply CLAUDE.md's trust-boundary decision test.
4. Verdict: HOLDS / MISCHARACTERIZED / FIXABLE / STALE.

[List entries with key, owner, reason, file, function.]

DELIVERABLE: write to <repo-root>/docs/audit/findings/<agent-role>.md
with per-entry verdict + aggregate signal + recommendation.

CWD: the current selected checkout/worktree root from `git rev-parse --show-toplevel`.
Use .venv/bin/python without syncing or installing into a symlinked worktree venv.
```

Always **write findings to a durable file under `docs/audit/findings/`** so the
session can be interrupted without losing work.

### Stage 5 — Synthesize, ticket, baseline

From the agent reports, produce:

1. **Audit summary doc** at `docs/audit/YYYY-MM-DD-cicd-allowlist-audit.md`
   with the inventory, growth rate, and per-category verdict.
2. **Local issue drafts** — one per confirmed-fixable category, citing the
   specific allowlist keys and the SME verdict. The operator triages and uploads
   selected findings to GitHub Issues separately.
   - This audit produces tickets about *exemption-corpus debt* (entries the
     enforcer correctly flagged but were exempted on weak grounds), not about
     *enforcer-script bugs* (false negatives, missing checks).
   - Compare prior audit reports before drafting duplicates, and verify old
     findings against HEAD; some may already be fixed.
3. **Local process issue drafts** for structural findings:
   - If growth rate > 25% in the audit window: ticket for a ratchet
     (per-PR allowlist-delta budget, or required burn-down lane).
   - If a rule has > 30% of all suppressions: ticket for rule split / re-tier.
   - If near-expiry entries exist: ticket for triage before expiry.
4. **Record the baseline in the audit report** with the new total + date.

## Output contract

The audit produces exactly these artifacts:

- `docs/audit/YYYY-MM-DD-cicd-allowlist-audit.md` (the summary)
- `docs/audit/findings/<agent-role>.md` per dispatched SME agent
- Local issue drafts in the report (only for *new* fixable findings)
- Updated baseline note in the audit report

## What this skill does NOT do

- Doesn't fix anything or publish issues — only audits. The operator triages
  local drafts before separately uploading selected findings to GitHub Issues.
- Doesn't modify enforcer scripts. Rule-split or rule-fix proposals become
  subtickets, not edits.
- Doesn't trust author reasons. Every suspect-category entry requires
  independent code review.
- Doesn't try to enumerate every entry. ~600+ entries is too many for a single
  audit pass — sample within each category, validate the *pattern*, and
  ticket the pattern.

## Anti-patterns observed in past audits

1. **"Same pattern as X" cascade** — one entry justifies itself by citing
   another, but X itself was never justified independently. Each entry must
   stand on its own.
2. **`expires: null` everywhere** — the lifecycle mechanism exists but isn't
   used. Push back: every `bugfix`/`feature`/`refactor`-owned entry should
   carry an expiry.
3. **Fingerprint-rotation justifications** — the reason describes when the
   fingerprint changed, not why the underlying code is exempt. These have lost
   their original justification.
4. **Ticket-tagged owners surviving ticket closure** — `P2-2026-…` owners
   should be retired when their ticket closes; periodically check that the
   referenced tickets are still open.
5. **Owner `-` or missing** — every entry must have an owner. Period.

## Cross-references

- `tier-model-deep-dive` skill — for the trust-tier decision test the SME
  agents apply.
- `AGENTS.md` — for the trust-tier posture and the operator-key custody rule;
  `judge-signature-workflow` for the current stage/fire commands and recovery
  semantics.
- The cicd-judge gate (write path) — see "The cicd-judge gate" section above;
  CLI in `elspeth-lints/src/elspeth_lints/core/cli.py`; CI in
  `.github/workflows/enforce-allowlist-judge-gates.yaml`; design notes in
  `notes/cicd-judge-cli-prototype-plan.md`.
- Prior audit: `docs/audit/2026-05-19-cicd-allowlist-audit.md` (the first
  application of this skill).
