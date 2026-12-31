# `docs/release/` — Release Histories and Snapshots

**Release:** 0.8.21 (2026-12-28)
**Audience:** Anyone navigating to release-level documentation
**Register:** Lightly technical / directory-index

This directory holds the current evaluator guides and the long-lived assurance
narrative.

The directory is intentionally small. **Current** documents are the maintained
tier for release 0.8.21. Superseded point-in-time
release docs and frozen historical snapshots are no longer part of the active
public docs tree; use git history or maintainer-local archives when historical
provenance is needed. New readers should start with the current tier below.

---

## Who should read what

If you only have time for one document, pick the row that matches your role.

| If you are… | Read first | Then |
|---|---|---|
| **An executive or assurance reader** evaluating the platform | [Project overview](../../README.md) | [`guarantees.md`](guarantees.md) for contractual claims |
| **Engineering leadership** scoping or sequencing work against the platform | [`platform-architecture.md`](platform-architecture.md) | Then `/CHANGELOG.md` for the current release in full and a summary of each earlier one back to 0.8.18 |
| **An engineer joining the project** | [`platform-architecture.md`](platform-architecture.md) | Then [`guarantees.md`](guarantees.md) for the contracts the code must uphold |
| **An auditor or integrator** verifying assurance claims | [`guarantees.md`](guarantees.md) (the assurance surface) | Then `/CHANGELOG.md` for the current release record and earlier upgrade notes; the repository's releases and commit history hold the line-by-line record |
| **Anyone investigating a specific historical decision or release** | The relevant commit in git history or a maintainer-local archive | The current release documents for subsequent context |

---

## Canonical sources of truth

Before diving into the documents below, know which sources they aggregate. **If a document in this directory contradicts a canonical source, the canonical source wins.**

- **Release changelog:** [`/CHANGELOG.md`](../../CHANGELOG.md) — the current release in full; earlier releases back to 0.8.18 are summarised to their upgrade notes and breaking changes, older entries are linked at its end, and the repository's releases and commit history hold the full record.
- **Architectural decisions:** [`/docs/architecture/adr/`](../architecture/adr/) — the binding ADRs.
- **In-code architecture analyses:** [`/docs/architecture/`](../architecture/) and the layer-import graph emitted by `elspeth-lints dump-edges --root src/elspeth --output edges.json`.

---

## Current documents (0.8.21, December 2026)

| Document | What it answers | Intended reader |
|----------|-----------------|-----------------|
| [`composer-guide.md`](composer-guide.md) | What freeform Composer can do, what readiness checks mean, and how a user completes or recovers a composition. | **Evaluators, program teams, operators, and technical reviewers.** Public-facing / lightly technical. |
| [`platform-architecture.md`](platform-architecture.md) | Current runtime surfaces, trust boundaries, audit-first behaviour, configuration validation, external-system boundaries, and adopter responsibilities. | **Evaluators, technical leaders, architects, and assurance reviewers.** Public-facing / technical. |
| [`sink-effect-recovery.md`](../runbooks/sink-effect-recovery.md) | The durable sink-effect recovery protocol, target-ledger requirements, and operator decisions after interrupted publication. | **Operators, plugin maintainers, and database owners.** Recovery runbook. |

The root project overview is the broad evaluator entry point. Engineering
readers should use the platform architecture and root changelog for current
implementation context. Each document states the release or schema epoch it
covers; where that differs from this index, the document wins.

## Assurance narrative (long-lived; refreshed per release)

| Document | What it answers | Status |
|----------|-----------------|--------|
| [`guarantees.md`](guarantees.md) | Audit, lineage, and trust-model guarantees ELSPETH makes. | **Layered assurance appendix.** §1–§10 preserve the original RC-3 contract language; §11–§14 add RC-5.2 authentication, secret-reference, multi-user-session, and composer-authoring guarantees; §15 adds durable token scheduling guarantees; §16 adds the 0.7.1 AWS ECS telemetry boundary. See the root changelog for later release changes. |

## Archived snapshots

Older release-cut and point-in-time documents are preserved through git history
and optional maintainer-local archives. They are no longer maintained; read them
for historical context only, not as current release guidance.

---

## When to add a new document here

- **Yes:** another comprehensive release summary at the next major RC; a refresh of the assurance narrative when `guarantees.md` is restructured; a release brief if the team needs an executive-tier write-up for a particular RC.
- **No:** detailed per-feature design docs after implementation; operational
  runbooks (`/docs/runbooks/`); ADRs (`/docs/architecture/adr/`).

When a new comprehensive summary supersedes an existing one, update this
README's *Current documents* table and remove the superseded document from
active docs. Maintainers may preserve it in a local ignored archive with the
date it froze. Apply the archive banner template (below) before archival.

## Archive banner template

Apply this banner verbatim at the top of any document before it is moved out of
active docs. It defends deep-link readers in git history or maintainer-local
archives against picking up stale content without the framing:

```markdown
> **ARCHIVED — <doc-class> captured at <date> (<release>).**
> This document records <topic> as it stood at <release>.
> <List the major intervening changes that make this document stale.>
>
> **For the current state, see** <link to the canonical current doc>.
```

Doc-class values currently in use: `Release notes`, `Post-mortem`, `Planning brief`, `Feature-inventory snapshot`. Add new classes only when an existing class genuinely does not fit.

In addition to the banner, every archived doc carries a metadata block under its title naming **Audience** and **Register** so that a deep-link reader sees the audience contract without needing to come back to this index.
