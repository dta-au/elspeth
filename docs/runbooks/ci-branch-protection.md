# CI Branch Protection Runbook

Ordinary CI jobs are covered by one aggregate required check, `CI Success`.
The ruleset also requires five `ci.yaml` jobs directly by name:
`Integration Tests`, `Combined coverage`, `Testcontainer (PostgreSQL
contention proofs)`, `Static analysis` and `State-engine catalog and selector
validation`. `Integration Tests` runs on push only, by design, so a pull
request's head commit is also pushed to a `release/**` branch before merge.
The composer redaction policy gate is a separate governance check because it
lives in its own workflow.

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
- `redaction-gate` from the `composer-redaction-gate` workflow required before
  merge
- Copilot code review optional

The `composer-redaction-gate` workflow is intentionally not declaratively
path-filtered. It starts for every pull request targeting `main`, `master`, or
an `RC*` branch, then its first shell step checks whether any
redaction-sensitive files changed. If none changed, the job exits successfully
with a "gate not applicable" summary. This always-starts/shell-skips shape
keeps the status check available for branch protection without leaving unrelated
PRs blocked on a skipped required workflow.

## CODEOWNERS Compensating Control

This repository is owned by a personal account, so a team-based CODEOWNERS rule
such as `@elspeth/security` is not available. Redaction-sensitive changes are
covered by `.github/workflows/composer-redaction-gate.yml`, which requires the
appropriate redaction-direction label and weakening rationale when the redaction
snapshot shrinks.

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
- the ruleset includes a required status check for `CI Success`
- the ruleset includes required status checks for `Integration Tests`,
  `Combined coverage`, `Testcontainer (PostgreSQL contention proofs)`,
  `Static analysis` and `State-engine catalog and selector validation`
- the ruleset includes the `redaction-gate` job from
  `.github/workflows/composer-redaction-gate.yml` as a required status check
- pull-request rules remain active, with
  `require_extra_approval_for_unattributed_changes: true`
- `strict_required_status_checks_policy` is `true`
