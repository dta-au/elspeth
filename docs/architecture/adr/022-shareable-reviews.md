# ADR-022: Shareable Reviews — Completion Gestures, Signed Tokens, and the Composer Completion Events Table

**Date:** 2026-05-19
**Status:** Accepted
**Deciders:** ELSPETH maintainer
**Tags:** ux-redesign-2026-05, phase-6, composer, audit, hmac, capability-tokens

## Context

Phase 6 of the UX redesign 2026-05 introduced three completion gestures the
composer surface offers a user once a pipeline is ready:

1. **Save for review** — freeze a snapshot of the composition and mint a signed link the user can share with a reviewer.
2. **Run pipeline** — the existing Execute path; the result-rendering layer branches on a per-transform capability tag to render a narrative summary when available.
3. **Copy YAML** — the existing YAML-export route, extended to record a Tier-1 audit event on every export.

Run-analysis is **not** a fourth verb. Narrative result rendering is a post-run
rendering layer that consumes Phase 5b interpretation events; it is not a
separate completion gesture.

This ADR records the architectural decisions made during Phase 6A (backend
implementation). The frontend (Phase 6B) consumes the wire shapes defined here.

## Decisions

### D1. Add `composer_completion_events_table` to the sessions DB

**Decision:** Phase 6 ships a new SQLite table `composer_completion_events` in the sessions database. Two event types in v1: `mark_ready_for_review` and `export_yaml`. Closed-enum CHECK constraint on `event_type`; nullable `payload_digest` and `expires_at` columns populated only for `mark_ready_for_review`.

**Why a new table, not an extension:**

* `proposal_events_table.event_type` is a governance-locked closed enum (`'proposal.created'`, `'proposal.accepted'`, `'proposal.rejected'`, `'trust_mode.changed'`). Extending it would conflate composer-time proposal decisions with completion-gesture decisions; each event family has its own writer path and its own audit invariants.
* `audit_access_log_table.writer_principal` is also a closed enum (`models.py:1241`). Completion-gesture events are not access-log entries.
* The Landscape audit DB records pipeline *execution* decisions (sources, transforms, sinks, gate routing). Composition-time decisions ("user marked a draft ready") belong to the composer audit domain, not the Landscape.

The pattern is **established** by Phase 18 (5b)'s `interpretation_events_table` — one new table per event family, closed-enum CHECK, nullable optional columns. Phase 6 is the third event family in this pattern.

**Precedent citation.** The "one new table per event family, closed-enum CHECK on `event_type`, append-only via `BEFORE UPDATE` / `BEFORE DELETE` triggers" pattern is established by Phase 18 (5b). The verifiable artifacts are:

* **Schema implementation history:** commits `2e390fc0b` and `93c374d63`.
* **Live schema:** `src/elspeth/web/sessions/models.py:460` (the `interpretation_events_table` definition itself, alongside `proposal_events_table` at line 423).
* **Live schema:** `src/elspeth/web/sessions/models.py` defines the
  `composer_completion_events_table` alongside the precedent table.

Phase 6 follows the precedent with one deliberate sharpening: where `interpretation_events_table` permits DELETE on PENDING rows for orphan recovery, `composer_completion_events_table` is fully append-only — both `BEFORE UPDATE` and `BEFORE DELETE` triggers are unconditional ABORT from day 1, correcting the Phase 18 omission tracked under legacy issue tracker `elspeth-9aba8da942`.

**Consequences:**

> 2027-01-01 — The replacement instructions below are historical. Keep the original stores unchanged with their application and use [new, empty stores](../../runbooks/staging-session-db-recreation.md#current-procedure).

* This is a schema-change cohort. Sessions DBs at an earlier
  `SESSION_SCHEMA_EPOCH` must be recreated on deployment. The validator
  (`src/elspeth/web/sessions/schema.py:_assert_schema_sentinels`) enforces this by
  refusing to start against a stale DB.
* `SESSION_SCHEMA_EPOCH` bumps from `3` to `4`. Operator runbook (Task 12 / `docs/guides/sharing-pipelines.md`) documents the DB-delete requirement.

### D2. Audit-first ordering, no telemetry-class carve-out

**Decision:** Both new audit events are recorded **synchronously, crash-on-failure** before the request returns. For `mark_ready_for_review` specifically, the sequence is:

1. Build the snapshot dict in memory.
2. Canonical-JSON-serialize and compute `payload_digest = sha256(bytes)`.
3. **INSERT the `composer_completion_events` row** (sync, crash-on-failure).
4. Write the blob to the payload store.
5. Sign the token.
6. Return the response.

**Why audit precedes blob:**

* If the audit insert fails, no blob is ever written. The user sees an error; no token is returned.
* If the blob write fails after the audit insert, the audit row stands as honest evidence of the attempt; no token is returned. A future reviewer who could somehow synthesize a token for the recorded `payload_digest` would receive `ResourceNotFound` from the payload store — a clean failure mode.
* The alternative ("blob first, audit second, retention reaps orphans") inverts audit primacy (the `logging-telemetry-policy` skill §Logging Policy: the audit write fires first, synchronously, crash-on-failure) and is explicitly forbidden. The blob's existence is not user-visible without a token, so a never-audited blob is operationally invisible — but a blob without an audit row is exactly the "evidence-without-record" anti-pattern the primacy rule exists to prevent.

For `export_yaml`, there is no blob; the audit row is the entire side effect. The discipline is the same: sync write before response.

### D3. Reuse the HMAC primitive, not the exporter API

**Decision:** The signing primitive is `hmac.new(key, msg, hashlib.sha256)` — the same primitive that backs `core/landscape/exporter.py::_sign_record`. The signing **API** is a new class (`ShareTokenSigner` in `web/shareable_reviews/signer.py`) — the exporter signs dict-keyed audit records by inserting a `signature` key alongside the data, while the shareable-link token is a URL-safe self-contained envelope with a length-prefixed wire format.

**Why a new API, not exporter reuse:**

* Payload shapes differ. The exporter signs records that get inserted into the L1 audit DB; the shareable-link token is a capability that travels in a URL.
* Threat models differ. The exporter signs records for **write integrity** (the record never reaches an attacker-controlled boundary before verification). The shareable-link token is **verified at an attacker-controlled boundary** — every token an arbitrary user submits to `GET /api/sessions/shared/{token}` goes through `verify`. This requires constant-time signature comparison via `hmac.compare_digest`, which the exporter does not use (it calls `.hexdigest()` and never verifies).
* Rotation cadences differ. The exporter signing key rotates with the audit DB; the shareable-link key is per-deployment and rotating it invalidates **all** outstanding shareable links (documented v1 behaviour).

The precedent for `hmac.compare_digest` at boundary verifiers is `core/payload_store.py:111,163` and `web/blobs/service.py:759`, both of which compare a caller-supplied content_hash against a stored hash. `ShareTokenSigner.verify` follows that pattern.

### D4. Store the save-for-review snapshot in a dedicated payload namespace

> 2027-01-01 — Payload cleanup is unavailable. [Plan for file growth](../../runbooks/database-maintenance.md#payload-retention).

**Decision:** The frozen snapshot is a content-addressable blob in a `FilesystemPayloadStore` rooted at `<web payload store base>/shares`. The `payload_digest` (sha256 hex of the JSON bytes, which keep the declared order of the pipeline) is the blob's address; it also rides in the signed token envelope so tamper detection covers both the token AND the blob. This uses the already mounted payload volume without a new setting. Run purge deletes only hash-addressed objects under the store it is pointed at; pointed at the parent store (the supported configuration), identical run bytes cannot delete a new share. Pointing purge's `--payload-dir` at `shares/` itself would defeat this, and the database-maintenance runbook says not to.

**Why payload store, not a new table:**

* `FilesystemPayloadStore` already provides content-addressable, integrity-verified blob storage. The dedicated namespace reuses it while separating share bytes from run retention.
* Share expiry is enforced by the token; the web app does not reclaim share bytes after expiry. A missing snapshot returns 404 with an "ask the sender for a fresh link" message.
* Content-addressing dedupes identical snapshots automatically. Two re-mints over an unchanged composition produce the same `payload_digest` and reuse the same blob.
* Reads try `shares/` first and fall back to the parent store only when the share object is absent. This preserves links minted before the namespace change without migration. Those legacy objects remain exposed to run purge when their bytes match a run payload. Integrity errors never trigger fallback.

**Frozen-at-mark-time discipline.** The snapshot blob carries the entire `AuditReadinessSnapshot` from the moment of marking. `resolve_token` reads `audit_readiness` directly from the blob; it never re-calls `ReadinessService.compute_snapshot`. Three reasons:

* **Audit-trail integrity.** A reviewer must see exactly what the owner saw at mark-time. A fresh readiness fetch could drift if validation state changes between mark and resolve.
* **Content-addressing completeness.** Freezing readiness into the blob means the `payload_digest` fingerprint covers the readiness panel too; `composer_completion_events_table.payload_digest` becomes an evidentially complete reference.
* **Permission-boundary collapse.** `resolve_token` never calls the readiness service, so the reviewer-vs-owner permission question never arises at resolve time.

### D4a. Pin `audit_readiness.checked_at` to `state_record.created_at`

**Decision:** Inside `_build_snapshot` (`web/shareable_reviews/service.py:215`), the `audit_readiness.checked_at` field is **normalised** before the blob is serialised: it is overwritten with `state_record.created_at.isoformat()` rather than carrying the live `datetime.now()` that `ReadinessService.compute_snapshot` stamps on each call.

**Why this pin is load-bearing for the content-addressing claim in D4:**

* `ReadinessService.compute_snapshot` stamps a fresh `datetime.now()` UTC timestamp on every call — by design, because the readiness panel in normal UI flow describes "as of right now."
* Without normalisation, the JSON bytes that feed `sha256(...)` would include a wall-clock timestamp that changes per call. Two `get_shareable_link` requests over an unchanged composition would produce **different** `payload_digest` values, breaking the content-addressing dedupe claim in D4 and undermining the evidential completeness claim in the Frozen-at-mark-time discipline note.
* `state_record.created_at` is the semantically defensible pin. The readiness panel inside the blob describes "what readiness signal accompanied the state when it was committed," not "when was this readiness query run." That framing matches what a reviewer needs to see: the readiness signal at the moment the composition was marked, frozen alongside the composition itself.

**Why this lives in the service, not in `ReadinessService`:** Bare `compute_snapshot` callers (the live UI panel, audit-readiness CLI) want the wall-clock timestamp. Only the share-mint path needs the pin. Pushing the normalisation up into `ReadinessService` would conflate "what time is it now" with "what time was the state committed," which is exactly the question this pin answers.

**Consequence — what an auditor sees:** `composer_completion_events_table.payload_digest` is a stable fingerprint of the (composition + readiness) pair. Re-minting the same composition twice yields the same digest, the same payload-store blob (content-addressed dedupe), and the same audit row payload_digest. A divergence between two digests over what should be the same composition is evidence of a real change.

### D5. Token expiry only, no revocation in v1

**Decision:** Tokens carry an `expires_at` field that the signer verifies. There is no per-token row in any database, no revoke endpoint, and no "invalidate all my tokens" affordance. Rotating the signing key invalidates **every** outstanding token immediately.

**Why no revocation in v1:**

* Per-token revocation would require a queryable index of outstanding tokens — that index is a schema change deferred to Phase 9 with the rest of the queryable shareable-reviews surface.
* Signing-key rotation is the v1 emergency mechanism if a key is leaked. The operator runbook (`docs/guides/sharing-pipelines.md`) documents this.
* A future dual-key acceptance window (graceful key rotation) is a Phase 9 follow-up.

### D6. Token is a capability, NOT an authenticator

**Decision:** `GET /api/sessions/shared/{token}` requires authentication (`Depends(get_current_user)`). The token authorizes a *specific authenticated user* to read a session they don't own — it does not log them in.

The capability resolves its snapshot from the share namespace with the D4 legacy-read fallback; possession of a valid token does not change run purge's treatment of legacy bytes.

**Why explicit authentication:**

* A capability without authentication is a public URL. Anyone who learns the URL gets the data.
* v1 assumes a single-deployment shared-organization use case: the recipient must have an account on the deployment.
* The route's docstring explicitly forbids "simplifying" the auth dependency away. A future maintainer who removes the dependency converts every shareable link into a public URL.

### D7. Three-verb completion model

**Decision:** Save-for-review, Run-pipeline (existing Execute path), and Copy-YAML are the three completion verbs. Run-analysis is **not** a fourth verb; narrative result rendering (Phase 6B Task 6) is the post-run rendering layer that consumes Phase 5b's `interpretation_events_table`.

**Why three, not four:**

* A fourth verb fragments the user's "I'm done composing" decision into two:
  "I want to run this" versus "I want to analyse this." In practice the user
  wants both, and the rendering layer is the natural place to surface the narrative.
* Narrative rendering depends on per-plugin opt-in via `capability_tags`. Phase 6A tags `BatchClassifierMetrics` and `BatchDistributionProfile` as the bootstrap pair; future transforms add the tag to opt in.

### D8. Open-vocabulary `capability_tags`, not a closed ClassVar boolean

**Decision:** The narrative-summary opt-in rides the existing open-vocabulary `BaseTransform.capability_tags` channel (`plugins/infrastructure/base.py:190`). The catalog already serializes the tag list to the wire (`web/catalog/service.py:333,345`). The frontend reads `capability_tags.includes("narrative-summary")` on the existing catalog response shape.

**Why this is the right shape:**

* `capability_tags` is *already* an open-vocabulary infrastructure designed for exactly this use case. Adding a `ClassVar[bool]` for each new opt-in would create N parallel discovery channels where one already exists.
* The catalog already serializes `capability_tags`. Phase 6 adds zero new fields to the wire — no Protocol modification, no TypeScript type extension, no new frontend hook field.
* A future opt-in (e.g. "supports-streaming-results") is a one-line plugin change with no infrastructure work.

### D9. A link can opt in to import (amendment, 0.8.11)

**Decision:** The owner chooses, per link, whether recipients may import a copy. Without the opt-in a link stays read-only exactly as D4–D6 describe; links minted before this amendment are read as view-only. With it, `POST /api/sessions/shared/{token}/import` creates a **new session owned by the recipient** holding a copy of the graph and of the files it uses. The shared session itself is never modified, so the "inspect view is read-only" boundary below still holds for the shared session; what changes is that a link can now hand file bytes to its holder.

**What the opt-in changes:**

* **Who can import.** Any signed-in identity holding the link that has the deployment-wide `user` role (`require_pipeline_user`); a signed-in identity without it gets 403 `user_role_required`. The token stays a capability, not an authenticator (D6), and the import uses the strict per-user rate limit, like opening a link.
* **Frozen files.** At mark time, every uploaded file the graph is attached to (a source's `blob_ref`, a `blob_rows` source's entries, transform inline-content markers) is read under the owner's session, checked against its recorded hash and size, and stored in the `shares/` payload namespace before the audit row is written. Only a ready file the user uploaded verbatim travels: a file the assistant wrote or a pipeline run produced refuses the share with 409 naming the file. The snapshot carries a private file manifest (names, MIME types, sha256 values, binding sites) and a private sink-path manifest, both bound by `payload_digest`; the inspect response exposes only file names and sizes. Later edits or deletion on the owner's side do not affect the frozen copy, and the owner cannot delete it. Legacy frozen files in the parent store remain readable through D4's fallback and remain purge-exposed.
* **Lifespan.** The owner picks 1, 7 or 30 days; `shareable_link_lifetime_seconds` becomes the maximum and the server refuses a longer value (422). Re-minting retains the expiry recorded by the mark-ready event, clamped to the mark time plus the current deployment maximum if that maximum was lowered. Once that expiry passes, the owner must mark ready again to record a fresh link. D5 is unchanged: there is still no per-link revocation.
* **Import.** The token, snapshot and every frozen file are read and verified before anything is created. The recipient's session is seeded through the ordinary YAML importer (credential, plugin-policy and redaction checks included), with each file copied into the new session as an ordinary blob under the recipient's quotas and every binding re-attached to the copy. A failure after the session exists archives it. The import is recorded as `shared_import` provenance in the new state's `composer_meta`; nothing is written on the owner's side.
* **Sink paths.** A sink `path`, `file` or `persist_directory` inside the owner's session `outputs/` or `blobs/` folder is recorded as a folder plus relative path and re-authored under the same folder of the recipient's session. Any other sink path does not travel. A recorded path that could leave the recipient's folder is an integrity error and no session is created.

**Amends D4's retention bullet:** nothing in the web app reclaims share content, so snapshots and frozen files stay stored after a link expires. Reclamation is tracked in [#356](https://github.com/dta-au/elspeth/issues/356).

**Design record:** [Shared graph import design](https://github.com/dta-au/elspeth/blob/02c8f9a6305347f837e6c067f6a53b99292c7b01/docs/superpowers/specs/2026-11-09-shared-graph-import-design.md).

## Consequences

### What this commits us to

* The two-event-type `composer_completion_events_table` is now the canonical home for composer completion-gesture audit events. Adding a third event type (e.g. a hypothetical "save draft" gesture) requires extending the closed CHECK constraint in a schema-change cohort, OR adding a separate table per the Phase 18 precedent.
* The HMAC-SHA256 + content-address envelope is the v1 signed-token contract. Bumping `ShareTokenPayload.version` is the forward-compat hook; a future v2 envelope would coexist via dual-version verify.
* The payload volume is a dependency of the shareable-reviews path. Operators must preserve its `shares/` subtree for links to remain usable; run payload retention does not govern new shares. Pre-change links still depend on parent-store bytes and can be broken by run purge.

### What this defers

* **Queryable shareable-reviews index** — "show me all the pipelines I've shared." Requires a separate table; Phase 9.
* **Per-token revocation** — rotate the signing key to revoke all; Phase 9 for graceful rotation.
* **Multi-user collaborative editing** — out of scope; the inspect view is read-only.
* **Org-level review queues / notification emails / Slack integrations** — out of scope.

### Initial Phase 6A deployment requirements

**2027-01-01.** For new deployments follow the [signing key setup](../../guides/sharing-pipelines.md#required-elspeth_web__shareable_link_signing_key) and keep all existing stores unchanged.

Two deploy-time gates from the historical Phase 6A operator notes:

1. **Delete the staging sessions DB** before deploying — `SESSION_SCHEMA_EPOCH` bumps from 3 to 4 and the validator refuses to start against the old DB. Any composer sessions saved since the Phase 18 deploy are lost; this is acknowledged cost.
   **Superseded (2027-01-01).** Preserve the existing stores. Use a [fresh Sessions database](../../reference/configuration.md#landscape-schema-epoch-61).
2. **Add `web.shareable_link_signing_key`** to staging config (generate with `openssl rand -base64 32`). The field is `Field(...)` (required, no default) — the service refuses to start without it.

The signing key is per-deployment, MUST be ≥32 bytes (HMAC-SHA256's digest size; the natural entropy floor for a tag produced by this hash — *not* the 64-byte block size), and MUST NOT appear in version control. Rotating it invalidates every outstanding shareable link.

## References

* Sessions schema and interpretation-events implementation history: commits
  `2e390fc0b` and `93c374d63`
* Runbook: [docs/guides/sharing-pipelines.md](../../guides/sharing-pipelines.md)
