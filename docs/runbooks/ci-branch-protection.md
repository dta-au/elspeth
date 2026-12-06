# CI Branch Protection Runbook

Ordinary CI jobs are covered by one aggregate required check, `CI Success`.
The ruleset also requires five `ci.yaml` jobs directly by name:
`Integration Tests`, `Combined coverage`, `Testcontainer (PostgreSQL
contention proofs)`, `Static analysis` and `State-engine catalog and selector
validation`. `Integration Tests` runs on push only, by design, so a pull
request's head commit is also pushed to a `release/**` branch before merge.
CodeQL and the composer redaction policy gate run in their own workflows and
are not required status checks (ruleset updated 2026-11-24).

## Required Repository Rules

The `main` ruleset should enforce:

- branch deletion blocked
- non-fast-forward pushes blocked
- pull requests required before merge, with extra approval for unattributed
  changes
- branches up to date before merge (strict required status checks)
- `CI Success` required before merge
- `Integration Tests`, `Combined coverage`, `Testcontainer (PostgreSQL
  contention proofs)`, `Static analysis` and `State-engine catalog and
  selector validation` required before merge
- no other required status checks: `CodeQL` and `redaction-gate` are not
  required
- Copilot code review optional

The `composer-redaction-gate` workflow is intentionally not declaratively
path-filtered. It starts for every pull request targeting `main`, `master`, an
`RC*` branch or a `release/**` branch; its job runs for same-repository pull
requests, and fork pull requests skip it. The job's first shell step checks
whether any redaction-sensitive files changed. If none changed, the job exits
successfully with a "gate not applicable" summary.

## CODEOWNERS and Redaction-Sensitive Changes

This repository is owned by a personal account, so a team-based CODEOWNERS rule
such as `@elspeth/security` is not available. Redaction-sensitive changes are
checked by `.github/workflows/composer-redaction-gate.yml`, which runs on pull
requests and requires the appropriate redaction-direction label and weakening
rationale when the redaction snapshot shrinks.

## Verification

Check whether the default branch is protected:

```bash
gh api repos/dta-au/elspeth/branches/main --jq '{name: .name, protected: .protected}'
```

Inspect active rulesets:

```bash
gh api repos/dta-au/elspeth/rulesets --jq '[.[] | {id,name,target,enforcement}]'
```

Inspect the active `main` ruleset, replacing the ID with the value from the
previous command:

```bash
gh api repos/dta-au/elspeth/rulesets/12348893 \
  --jq '{name: .name, enforcement: .enforcement, rules: [.rules[] | {type, parameters}]}'
```

Acceptance check:

- `main` reports `protected: true`
- the active branch ruleset targets `~DEFAULT_BRANCH`
- the ruleset's required status checks are exactly these six contexts:
  `CI Success`, `Integration Tests`, `Combined coverage`, `Testcontainer
  (PostgreSQL contention proofs)`, `Static analysis` and `State-engine catalog
  and selector validation`
- pull-request rules remain active, with
  `require_extra_approval_for_unattributed_changes: true`
- `strict_required_status_checks_policy` is `true`
