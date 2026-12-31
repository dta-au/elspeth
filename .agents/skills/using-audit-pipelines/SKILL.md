---
name: using-audit-pipelines
description: "Use when decisions require verifiable provenance, tamper-evident exports, or defensible retention and replay limits. Ordinary application logging does not require this workflow."
---

# Audit pipelines

Produce a decision-evidence contract that a separate verifier can check. Preserve the difference between an operational event, a recorded decision, and proof of that decision.

## Disclosure boundary

Keep full signed waivers and identifiers restricted. Only publish a non-sensitive commitment to an approved destination after separate authorization. This skill does not authorize destruction, signing or disclosure.

## Work from the affected contract

1. Identify the decision types, producers, consumers, adversaries and evidence obligation. Reuse the existing schema and storage when repairing one failure.
2. Bind inputs, ruleset/policy version, code identity and output. Specify the canonical bytes and version boundary before choosing hashes or signatures.
3. Choose chain/export construction, key custody, rotation and recovery against the threat model. State residual risks and independent verification steps.
4. Reconcile content retention/redaction with integrity witnesses and legal requirements verified for the deployment. State what the trail cannot reconstruct.
5. Exercise canonicalization vectors, alteration/deletion, key rotation, restore and bounded export cases applicable to the change. Record results and omissions.

## Scope and completion

A local repair needs the affected contract, evidence and checks. For a new audit system, use the scope tiers in decision-log-architecture.md and consistency checks in the references; create numbered artifacts only when their consumers need them. A signed chain proves integrity under stated custody assumptions, not that recorded inputs were truthful.

Use the user’s existing intent and authorization. Ask only for missing information that materially changes the result; use additional reviewers when they address a concrete uncertainty. Treat unavailable checks as gaps rather than successful verification.

## Focused references

Read only the relevant sections. These are optional technical references, not a required reading sequence or a checklist of artifacts to manufacture. Verify version-specific recipes against the installed toolchain.

The sheets describe possible designs. ELSPETH 0.8.21 keeps stored payload files and rejects `payload_store.retention_days`.

| Concern | Reference |
|---|---|
| Audit-Aware Logging vs Observability | [audit-aware-logging-vs-observability.md](audit-aware-logging-vs-observability.md) |
| Canonical Encoding for Fingerprinting | [canonical-encoding-for-fingerprinting.md](canonical-encoding-for-fingerprinting.md) |
| Decision-Log Architecture | [decision-log-architecture.md](decision-log-architecture.md) |
| Decision Provenance | [decision-provenance.md](decision-provenance.md) |
| Fingerprint Chains and Integrity | [fingerprint-chains-and-integrity.md](fingerprint-chains-and-integrity.md) |
| Immutable Storage Patterns | [immutable-storage-patterns.md](immutable-storage-patterns.md) |
| Partial Replay from an Audit Trail | [partial-replay-from-trail.md](partial-replay-from-trail.md) |
| Performance Budget for Audit-Grade Pipelines | [performance-budget-for-audit-grade-pipelines.md](performance-budget-for-audit-grade-pipelines.md) |
| Retention, Expiry, and Right-to-be-Forgotten | [retention-expiry-and-rtbf.md](retention-expiry-and-rtbf.md) |
| Signing and Export Integrity | [signing-and-export-integrity.md](signing-and-export-integrity.md) |
| Threat Model for Audit Logs | [threat-model-for-audit-logs.md](threat-model-for-audit-logs.md) |

## Attribution

This directory adapts the audit pipelines skill pack, version 2.0.0, by
tachyon-beep. The skill and its reference sheets are distributed under
Creative Commons Attribution-ShareAlike 4.0 International.
[Original source](https://github.com/tachyon-beep/skillpacks/tree/721b7c5b298237302446321cbdb9a975461d29af/plugins/axiom-audit-pipelines) · [License](https://creativecommons.org/licenses/by-sa/4.0/)

The ELSPETH edition adds disclosure and authorization guidance to the skill
and retention sheet, and removes a reference to another plugin from the
audit log threat model.
