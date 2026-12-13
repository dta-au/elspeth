# Publication check evidence

`scripts/cicd/check_release_required_checks.py` reads the active `main` ruleset
before any image build or registry login. Every required context must succeed;
the gate preserves GitHub App bindings and the explicit CodeQL context alias.
It does not modify branch protection or permit a manual dispatch to bypass CI.

At the time of release promotion PR #269, CI and CodeQL ran on main pushes.
Cohort attribution and composer redaction ran on pull requests. The new main
merge commit had neither PR-only context, and publication stopped despite
successful reviewed PR checks and successful main CI.

## Accepted proof

The verifier evaluates checks and statuses on the immutable image SHA. Every
context required by the live ruleset must have successful evidence on that
commit. Missing, pending, failed, cancelled or skipped checks refuse
publication.

## Event and commit binding

For `workflow_run`, `IMAGE_SHA` comes from the completed CI run's `head_sha`,
because the event's `github.sha` can be a later default-branch tip. Tag pushes
and manual dispatches use their event SHA. All publisher checkouts, immutable
image tags and OCI revision labels use `IMAGE_SHA`; smoke and version promotion
consume the verified image digests. No workflow dispatch or tag is created by
the gate.

Gate code is checked out from the image commit. Rerunning a historical failed
publication therefore uses its historical checker.

## Verification

Regression tests exercise the production CLI and API parsers with offline
GitHub-shaped fixtures. Controls cover complete and missing exact-image
evidence, App bindings, pagination and newer refusal states. Workflow tests
pin event-selected SHA, trusted-push admission and checkout and metadata
identity. These tests make no provider calls and do not publish images.
