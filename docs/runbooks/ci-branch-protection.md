# CI Branch Protection Runbook

Ordinary CI jobs are covered by one aggregate required check, `CI Success`.
The ruleset also requires five `ci.yaml` jobs directly by name:
`Integration Tests`, `Combined coverage`, `Testcontainer (PostgreSQL
contention proofs)`, `Static analysis` and `State-engine catalog and selector
validation`. `Integration Tests` runs on push only, by design, so a pull
request's head commit is also pushed to a `release/**` branch before merge.
CodeQL runs in its own workflow and is not a required status check (ruleset
updated 2026-11-24).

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
- no other required status checks (`CodeQL` is not required)
- Copilot code review optional

## CODEOWNERS and Redaction-Sensitive Changes

This repository does not use a team-based CODEOWNERS rule for
redaction-sensitive changes.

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
