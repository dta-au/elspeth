# CI Branch Protection Runbook

Ordinary CI jobs are covered by one aggregate required check, `CI Success`.
The ruleset also requires five `ci.yaml` jobs directly by name:
`Integration Tests`, `Combined coverage`, `Testcontainer (PostgreSQL
contention proofs)`, `Static analysis` and `State-engine catalog and selector
validation`. CodeQL runs in its own advisory workflow.

Required checks run on the exact commit they report on. For a pull request,
that is its head commit. For a push, it is the commit that triggered the
run. For a release tag, use the CI run on the exact commit the tag points
to as release evidence.

## Qualify a release pull request

For a same-repository `release/**` pull request to `main`, add the
`ci:run-release` label or mark the draft ready for review. The event starts
full CI, including `Integration Tests`. While the PR remains a `release/**`
PR to `main`, an event that does not qualify it, such as adding another label
or editing the title or body, skips all jobs on a draft and posts a red
`CI Success` on a non-draft. Pushing to a qualified release PR cancels its in-flight
deliberate run. Re-qualify the new head. To re-qualify, remove and re-add
`ci:run-release`. Check that the required statuses pass before merging.

Retargeting a `release/**` PR to `main` requires qualification on the new
base. Retargeting it away from `main` to a branch covered by the workflow
(`master`, `RC*` or `release/**`) triggers full CI on the edit.

Every full CI run includes `Integration Tests`, including same-repository
Dependabot PRs and PRs into release branches. The ordinary shards run the
integration tests without provider credentials. The required check passes
only when those shards and `Combined coverage` both succeed. `CI Success`
rejects a skipped, cancelled or failed `Integration Tests` check.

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
  --jq '{name: .name, enforcement: .enforcement, conditions: .conditions, rules: [.rules[] | {type, parameters}]}'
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
