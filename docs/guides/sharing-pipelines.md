# Sharing Pipelines for Review

Operator runbook for the Phase 6 shareable-reviews feature. Covers the
deploy-time configuration, the lifecycle of a shareable link, and the
recovery procedure when a signing key is compromised or rotated.

## When to use this feature

A composer user with a valid composition state can mint a **shareable
link** that lets a different authenticated user view a frozen snapshot of
the pipeline and, only when the owner allows it, import a copy (below). The
reviewer sees:

* The composition graph (sources, transforms, sinks), as a redacted
  public projection.
* The rendered YAML, from the same public projection.
* All six rows of the Audit Readiness panel as they stood at mark-time
  (the `secrets` row's detail is withheld).
* Who shared the pipeline and when, plus the link's expiry.

The reviewer cannot edit, execute, or fork the shared session. The
inspect view is purely read-only.

The owner can also tick **Let recipients import a copy** when creating the
link. A recipient of such a link sees **Import a copy into my workspace**,
which creates a new session of their own holding a copy of the graph and of
every uploaded file it uses (see [Import-time](#import-time)). The shared
session is never modified. Links created without that option stay view-only.
The 0.8.21 candidate refuses links from earlier releases.

## Deployment requirements

### Required: `web.shareable_link_signing_key`

The web service refuses to start without this key configured. Generate
it once per deployment:

```bash
openssl rand -base64 32
```

The output is a 44-character base64 string (32 bytes of entropy). Store
the result in your staging / production configuration under
`web.shareable_link_signing_key` or set the environment variable
`ELSPETH_WEB__SHAREABLE_LINK_SIGNING_KEY` to the same value.

The key must:

* Be at least 32 bytes (base64-decoded). Shorter keys are rejected at
  service startup, as are string values that are not valid base64.
* Not appear in version control, logs, chat transcripts, or screenshots.
* Be different from any audit-signing key the deployment uses — the
  shareable-link key has a different rotation cadence and a different
  blast radius.

**Rotation invalidates every outstanding shareable link.** Once you
rotate, every link a user previously copied returns 401. Document the
planned rotation cadence with your operations team, and prefer NOT to
rotate unless the key has been leaked.

### Optional: `web.shareable_link_lifetime_seconds`

Default: **30 days** (`2592000`).

This is the longest lifetime a link can have. The owner picks 1 day, 7
days or 30 days for each link; the dialog offers only the choices at or
below this maximum and defaults to the longest of them. When none fits (a
maximum below one day) the dialog says so and the link lasts the maximum.
The server refuses a longer `lifetime_seconds` with 422. Re-minting retains
the expiry recorded at mark time, clamped to mark time plus the current maximum
if the operator lowers it. It cannot extend the recorded expiry. The signer's
`verify()` rejects tokens past their expiry regardless of their HMAC
signature. Operators may lower or raise this to match their review cadence;
values must be `> 0`.

New snapshots and frozen files live under `<web payload store base>/shares` on
the deployment's payload volume. Nothing in the web application deletes them after
the link expires (`payload_store_retention_days` does not apply). Identical
share bytes are stored once. Reclamation is tracked in
[#356](https://github.com/dta-au/elspeth/issues/356). Payload purge is not
available in this release.

## First-deploy operator action

Since 0.8.1, shareable-review state is part of the broader web session
database contract. The 0.8.21 candidate expects `SESSION_SCHEMA_EPOCH=85`
and `SQLITE_SCHEMA_EPOCH=55`. Confirm both against the deployed service's
live schema constants before a fresh installation.

Sessions epoch 85 records the version of the credential check as 3 and stores
advisor checkpoint records without `email_redactions`. Epoch 84 records the
operation that every completed web Composer tool call was admitted as. Epoch 83 records the tools required
by each post-call hint and omits hints from source and sink inventories.
Epoch 82 records shared pipeline
imports, their files and publication attempts. It retains the Composer tool
effect receipts from epoch 80 and the private replay indexes from epoch 81.
ELSPETH refuses Sessions stores from earlier releases and epoch-80,
epoch-81, epoch-82, epoch-83 and epoch-84 stores from earlier 0.8.21 builds. Preserve
those stores and their compatible applications. Provision a new epoch-85
Sessions store.
There is no migration. Preserve epoch-51, epoch-52 and epoch-53 Landscape stores with
their original payload stores and compatible applications. Use a separate
epoch-55 Landscape target and a new, empty payload directory for the candidate.
Old share links stop working at upgrade and library entries do not carry
over. Export pipelines you need before upgrading and issue new links from
the new deployment.
Drain and isolate old and new workers. They must never share these stores.
Compatibility keys do not automatically evict old replicas.

**Temporary deployment policy:** only fresh/new stores are supported until
explicit revision; this policy has no fixed expiry. Preserve existing stores:
do not delete, recreate, restamp, migrate or silently modify them to satisfy
the candidate. A stale store or predecessor transition is a stop condition,
not permission to reset it. An approved historical compatibility receipt cannot
override this policy.

### Historical schema changes

The following records explain earlier schema boundaries; they do not authorize
an existing-store transition under the current policy. Landscape epoch 30 adds durable
row_union barrier
attribution, and epoch 31 closes scheduler work-item status over the public
six-state vocabulary. Epoch 32 adds atomic, durable aggregation result receipts
for transform, passthrough, and empty outputs so recovery does not replay a
completed plugin call. Epoch 33 gives token outcomes a composite
(run_id, token_id) access path so run-scoped per-token reads resolve through
one index. Epoch 34 adds the unified-lineage groundwork tables
(`token_lineage_frames`, `group_records`, `group_losses`) and
`token_work_items.lineage_path_json`. Epoch 35 flips lineage onto that
groundwork: the tri-column `fork_group_id`/`expand_group_id`/`branch_name`
discriminators are retired and `token_lineage_frames`/`lineage_path_json`
become the sole lineage truth. Epoch 36 binds coalesce effects to their
non-null lineage group. Epoch 37 widens the auth provider CHECK constraints on
`auth_events` and `run_attributions`, and epoch 38 adds the
`scheduler_events.seq` replay key that orders scheduler transitions. Epoch 39
adds immutable web run-start permit binding and recoverable pre-effect admission
state. Session epoch 54 adds durable Composer progress snapshots and exact
request lifecycle leases. Session epoch 55 adds identity ownership constraints,
approval revocation provenance and durable admission decisions. Session epoch 56
preserves sparse proposal arguments and structured validation errors. Landscape epoch
40 adds call token measures and quota-policy/secret-wiring admission evidence.
Session epoch 57 and Landscape epoch 41 replace the fallback-template digest
with the approved prompt artifact anchor. Session epoch 58 widens the three quota
policy limits to 64-bit integers and makes token-ledger prompt/completion measures
nullable: unknown usage is NULL, never zero. Landscape epoch 42 requires
admission evidence v2 with per-principal token quota usage and limits; stored
v1 evidence is incompatible. Session epoch 59 adds timestamp-leading indexes for
container-wide quota scans. Session epoch 61 established freeform as the
Composer default; predecessor session databases do not match that schema.
Session epoch 62 requires nullable backend suggestions in durable advisor
completion gates and rejects older stores at startup before session reload.
Session epoch 63 makes the `blob_inline_resolutions.content_hash` CHECK and the
four `blob_replacement_cleanups` evidence-hash CHECKs enforce the full lowercase
SHA-256 shape rather than the length alone, and gives every remaining session
digest column its own shape CHECK. Landscape epoch 43 does the same for every
Landscape digest column.
It also adds `interpretation_events.surface_origin`: review cards raised by
the state-revert, YAML-import and E2E-seed routes now record that origin with
empty LLM provenance, where they previously wrote the route name into the
model, provider and `composer_skill_hash` columns.
A Landscape store below the deployed epoch is stale. Current SQLite and
PostgreSQL inspection does not transform a predecessor schema in place.
Preserve the store and stop deployment. The
[staging session DB recreation runbook](../runbooks/staging-session-db-recreation.md)
describes a historical reset procedure; it does not authorize deletion,
recreation, restamping or migration under the current fresh-store-only policy.

The shareable-link signing key is still required. Generate and configure it
before returning the service to users.

## Lifecycle of a shareable link

The owner marks a snapshot once and can request a fresh link for that same
snapshot. Reviewers can inspect the snapshot or, with permission, import it.

### Mark-time

The owner performs **Save for review**, labelled **Share inspect link** in
the composer UI (`POST /api/sessions/{session_id}/mark-ready-for-review`).
The backend:

1. Runs validation against the current composition state. Validation
   failures return HTTP 409 — the user fixes the errors and tries again.
2. Computes the Audit Readiness snapshot. If any row's `status` is
   `error`, returns 409 — sharing a known-broken state is share-theatre.
3. **If import is allowed** (`allow_import: true`), reads every uploaded
   file the graph is attached to (a source's `blob_ref`, a `blob_rows`
   source's entries, transform inline-content markers) and checks each
   against its recorded hash and size. Only a ready file the user uploaded
   verbatim can travel; any other refuses the request with 409 naming the
   file. Stored bytes that fail their own hash check, or are missing from
   storage, fail the request with 500 instead. The request must carry
   `file_manifest_fingerprint`, the fingerprint the file preview returned
   (422 without it). If the files that would be frozen no longer match it,
   the request is refused with 409 (`error_type: share_files_changed`) and
   the dialog reloads the list so the owner confirms the current files. It
   also records each sink output path that lies inside the owner's session
   `outputs/` or `blobs/` folder.
4. Freezes the entire snapshot (composition + YAML + readiness panel, and
   for an import link the private file and sink-path manifests) into a
   JSON blob and computes its sha256 content-address. The composition keeps
   the order in which the pipeline declares its sources and branches.
5. **Records the request** in Sessions as a `mark_ready_for_review` event.
   Its ID identifies this share grant.
6. **Stores the snapshot and files** in the dedicated `shares` directory
   and commits the active grant in Landscape with all its dependencies.
7. **Signs the link** for that grant ID, generation, namespace, permission,
   snapshot digest and expiry. The token also identifies the originating
   session, composition state and owner.
8. Returns `{token, share_url, expires_at, payload_digest}` to the UI.

Before the owner confirms, the dialog reads
`GET /api/sessions/{session_id}/shareable-files`: the files an import link
would carry (name, size, where each is used), whether the graph can be
shared for import and why not, `max_lifetime_seconds`, and, when the graph
can be shared for import, `manifest_fingerprint`. The fingerprint covers
each file's content hash, size, name, type and every place it is used. It
judges each file from its stored record and reads no file content.

The event records the digest and expiry. An interrupted request can leave
this event without an active grant. In that case the server cannot issue a
link and the owner must share again.

### Re-minting an existing grant

`GET /api/sessions/{session_id}/shareable-link` mints a fresh token for
the current composition state's existing mark-time snapshot. It checks the
event against the active grant and reads the snapshot under a temporary
pin. A fresh nonce distinguishes each token. The original grant and expiry
stay fixed. A lower deployment maximum can shorten the new link's lifetime.
Re-minting creates no new completion event or snapshot and leaves the
mark-time readiness results unchanged.

If the current state has no mark, its grant or snapshot is unavailable, or
the expiry has passed, re-minting returns HTTP 409. The owner must click
**Share inspect link** to share again. This reruns the validation, completion
and readiness gates, records a new audit event and stores a snapshot.

### Published library payloads

Published library YAML lives under `<web payload store base>/library`. Include
it in the web payload backup set. Republish the entries you need after the
0.8.21 cutover. The new deployment has no record of entries in the old store.
If an entry exists in the current deployment but its payload is unavailable,
a fork returns 409 `library_payload_unavailable` with a republish instruction.

### Resolve-time

The reviewer follows the share URL. The frontend opens the SPA at the
hash route `#/shared/{token}` and makes a backend call to
`GET /api/sessions/shared/{token}`. The backend:

1. **Authenticates the reviewer.** The token is a CAPABILITY, not an
   authenticator — the reviewer must be logged in. Anyone with the URL
   but no account on the deployment gets 401.
2. **Verifies the token signature** via constant-time HMAC comparison.
   Any tampering, signature mismatch, malformed envelope, or expired
   `expires_at` returns 401 with a generic "invalid or expired" message
   (the failure mode is deliberately not disclosed).
3. **Checks the active grant** and holds a temporary read pin while it
   reads and presents the snapshot. A closed grant returns 401. A missing
   local snapshot returns 404. The server uses only the grant's dedicated
   store, even if the same bytes exist in the run payload directory.
4. **Returns the frozen snapshot** including the mark-time readiness
   panel, as a redacted public projection of what the owner saw. All
   six readiness rows are present, but the `secrets` row's `detail` is
   nulled; the graph and YAML are `generate_public_composition_dict` /
   `generate_public_yaml` output, which excludes source and sink path
   carriers, nested transform persistence paths, blob identifiers, and
   bind-source markers.

The resolve path does NOT call `ReadinessService.compute_snapshot` —
the audit_readiness field is read directly from the frozen blob. This
guarantees the reviewer sees the owner's mark-time view, not a drifted
fresh-fetch view. For an import link the response also lists the frozen
files by name and size; it never carries their hashes, blob ids or paths.

### Import-time

On a link that allows import, the recipient clicks **Import a copy into my
workspace** (`POST /api/sessions/shared/{token}/import`). Any signed-in user
with the deployment-wide `user` role who holds the link can import it; the
request uses the same strict per-user rate limit as opening the link. The
backend:

1. **Verifies and reads everything first:** the token (401 if tampered or
   expired), the import opt-in (403 for a view-only link), the snapshot and
   every frozen file (404 "ask the sender for a fresh link" if one is gone).
2. **Prepares a private copy** in Sessions and records its acceptance in
   Landscape while the grant and read pin are valid. The recipient now has
   an independent copy. The new session stays hidden until publication.
3. **Copies each frozen file** into it as an ordinary upload, under the
   recipient's storage quotas (413 when over quota).
4. **Seeds the graph** through the ordinary YAML importer, with its credential,
   plugin-policy and redaction checks, re-attaching every file binding to the
   recipient's copy and re-basing each recorded sink path under the same
   folder of the recipient's session. A sink path outside the owner's session
   folders does not travel and must be set in the copy. A graph using a
   plugin the recipient may not use is refused with 422; the body carries no
   text, only `error_code`, `component_id` and `plugin_id`, from which the
   import page names the component and why it is unavailable. The YAML
   size cap and the credential check also answer 422, and the seeder's other
   refusals answer 400 with a plain-language detail.
5. **Publishes the new session** and records `shared_import` in the new
   state's `composer_meta` (the snapshot digest, the sharer and each
   file's copy). Failure before publication can archive an unfinished
   draft. A lost response after publication leaves the result available.

Each POST starts a distinct import unless the client supplies an
`Idempotency-Key` header. Use one canonical UUID per intended copy.
Retry with the same account, authentication provider, token and key to
recover the accepted copy or retrieve its published session and state IDs,
even after the original grant expires. The owner receives no notification.

## YAML export audit

Every call to `GET /api/sessions/{session_id}/state/yaml` records an
`event_type='export_yaml'` row in `composer_completion_events_table`.
The row carries the actor (user_id), the composition_state_id, and the
timestamp. `payload_digest` and `expires_at` stay NULL — YAML export
does not mint a token or write a blob; the audit row is the entire side
effect.

Two YAML exports of the same state produce two distinct audit rows
(append-only audit table, no deduplication).

## Recovery procedures

### A signing key has been leaked

**Symptoms:** unauthorized share URLs appearing; an attacker has
unauthenticated access (note: they still need an account on your
deployment to call the inspect route — the token grants *which session*
they can read, not *whether they can read at all*).

**Procedure:**

1. **Generate a new signing key** with `openssl rand -base64 32`.
2. **Update the deployment configuration** with the new value (env var
   or config file).
3. **Restart the web service.** The service will load the new key and
   reject every outstanding token immediately.
4. **Notify users** that previously shared links have been invalidated.
   The re-mint API can issue a token under the new key while the grant
   remains active, the snapshot is available and the link has time left.
   In the UI, click **Share inspect link** to share for review again,
   subject to the normal gates.

### A snapshot is missing from the current payload store

**Symptoms:** the reviewer's GET returns 404 with "ask the sender for
a fresh link."

**Procedure:**

1. The owner of the original session opens the composer at that
   session.
2. The owner performs **Save for review** again by clicking **Share inspect
   link**. Resolve any validation, completion or readiness blockers first.
   This records a new mark-time audit event and stores a new snapshot;
   re-minting alone cannot restore a deleted blob.
3. The owner sends the new URL to the reviewer.

The new snapshot describes the current composition and newly computed
readiness, not a recovery of the deleted historical snapshot. Send the URL
returned by this new mark; the audit trail records both mark events.

### The sessions database is lost

The `composer_completion_events_table` rows record who shared each
snapshot. A signing key and the snapshot bytes cannot reconstruct that
history. Keep the affected deployment offline and follow the
[matched restore procedure](../runbooks/staging-session-db-recreation.md).
Do not attach the old payload store to a fresh database.

## Troubleshooting

### Service refuses to start with "shareable_link_signing_key Field required"

The `web.shareable_link_signing_key` field is not set. Generate one
with `openssl rand -base64 32` and add it to the configuration.

### Service refuses to start with "shareable_link_signing_key must be at least 32 bytes"

The configured key is shorter than 32 bytes (base64-decoded). Regenerate
with `openssl rand -base64 32` and replace.

### Service refuses to start with "shareable_link_signing_key string inputs must be base64-encoded"

The configured value is a string that is not valid base64. String inputs
are base64-decoded at the boundary — never utf-8-encoded — so a
passphrase or a hex string is refused outright. Regenerate with
`openssl rand -base64 32` and replace.

### Service refuses to start with a `SESSION_SCHEMA_EPOCH` mismatch

The sessions DB predates the running code. Stop the candidate deployment and
preserve both stores. Under the temporary fresh-store-only policy, do not
delete, recreate, restamp, migrate or silently modify either store to satisfy
the candidate. Writable, read-only and inspection opens do not migrate any
predecessor Landscape epoch. Do not roll older code over a database initialized
by newer code. Diagnose the incompatibility with read-only inspection; a reset
or predecessor transition is outside the current policy.

### `POST /mark-ready-for-review` returns 409 with "No composition state exists for this session"

The session has never committed a composition state. `GET
/sessions/{session_id}/shareable-link` returns the same detail.

### `POST /mark-ready-for-review` returns 409 with "composition validation failed"

The composition has validation errors. Fix them in the composer and try
again.

### `POST /mark-ready-for-review` returns 409 with "interpretation review cards are waiting"

Validation halted only because LLM interpretation review cards are
unresolved; there are no errors to fix. Resolve the cards in the
composer and try again. The refusal is deliberate — a reviewer of an
un-reviewed composition would be attesting over unresolved cards.

### `POST /mark-ready-for-review` returns 409 with "composition completion gates have not passed"

Validation succeeded, but a completion gate — advisor sign-off, for
example — withheld `completion_ready`. Resolve the reported blockers and
try again. This is the axis the Save-for-review button is disabled on,
so the button normally forecloses this refusal.

### `POST /mark-ready-for-review` returns 409 with "readiness panel reports an error"

The audit-readiness panel has at least one row with `status == "error"`
— typically an unresolved validation issue, a missing secret reference,
or a plugin-trust gap. Resolve the error and try again. A row with
`status == "warning"` does not trip this gate. Pending LLM
interpretations are not an example of a non-blocking warning: they do
surface as a warning row, but the request is refused earlier, at the
validation gate, with "interpretation review cards are waiting".

### `POST /mark-ready-for-review` returns 409 with "composition changed while preparing the review snapshot"

Validation and readiness were computed against different composition
versions — the state moved while the snapshot was being prepared. Retry
against the current state.

### `POST /mark-ready-for-review` returns 409 with "Session operation is already active"

Marking ready is a writer: it takes COMPOSE authority on the session and
refuses while another compose operation holds the lease. Wait for the
in-flight operation to finish, then retry.

### `GET /sessions/{session_id}/shareable-link` returns 409

The re-mint route refuses when the current state has never been marked
ready ("mark this composition ready for review before requesting a
shareable link"), when the recorded expiry has passed ("This share link
has expired. Share for review again to create a new link."), or when the
mark-time event has no matching active grant or available snapshot
("This review is unavailable. Share for review again to create a new link.").
All require **Share for review** again
(the **Share inspect link** button), with its normal gates and audit write.

### `GET /sessions/shared/{token}` returns 401 unexpectedly

* The token has expired (`shareable_link_lifetime_seconds` past).
* The signing key has rotated since the token was minted.
* The token was truncated or tampered in transit (URL-decoding issues
  in email clients are a common cause).

Ask the sender to re-mint and resend while the recorded expiry is still in
the future; otherwise the owner must share for review again.

### `GET /sessions/shared/{token}` returns 404

The snapshot is no longer in the payload store. Ask the sender to **Save for
review** again and send the newly returned URL. Re-minting cannot restore the
blob.

### `POST /mark-ready-for-review` returns 409 naming a file

The link was created with import allowed and a file the graph uses cannot
travel: it is missing or not ready, has no recorded hash, was written by the
assistant, or was produced by a pipeline run. Only files the user uploaded
travel. Re-attach the file, or create a view-only link. A 409 saying the file
"changed while preparing the share" or "does not match its recorded content"
means it was replaced while the link was being created; retry.

A file whose stored bytes no longer match their recorded hash, or whose bytes
are missing from storage, is not a 409: the request fails with 500 and no
link is created. That is storage corruption or loss, not something the user
can fix by retrying; investigate the blob store.

### `POST /mark-ready-for-review` returns 422 "a shared link can last at most …"

The requested lifetime is longer than `shareable_link_lifetime_seconds`.
The dialog offers only lifetimes the deployment accepts.

### `POST /sessions/shared/{token}/import` returns 403

Either the link is view-only ("This share link does not allow import"), or
the recipient's account lacks the deployment-wide `user` role
(`error_type: user_role_required`). The import page names which.

## Frontend surfaces (post-Phase-6B)

The user-facing entry points landed by Phase 6B:

* **Completion bar** — `components/composer/CompletionBar.tsx`. Mounted
  in the pipeline artifact action bar. Renders, in DOM order: Share inspect
  link (the Save-for-review operation), Import YAML (only when the per-user
  `show_advanced` preference is on), and Run pipeline. There is no Export YAML button —
  export lives on the YAML artifact tab's Copy/Download controls and on
  the command palette (Ctrl+Shift+Y). Run pipeline is not co-equal: it
  carries the danger-family red fill and is isolated at the bar's right
  edge, while Save and Import stay in the left cluster. The
  Save-for-review button is client-side-disabled when the backend-owned
  completion-readiness flag is not true — which includes the case where
  validation has not yet run — or while a mark request is in flight; its
  tooltip is the first completion blocker's detail. This mirrors the
  backend's `completion_not_ready` gate and is deliberately stricter
  than Run pipeline: a composition can be validation-valid and still
  have the button disabled.
* **Save-for-review dialog** —
  `components/composer/SaveForReviewDialog.tsx`. Mounted at app-root so
  the verb can open it from any focused view. It opens on a configure
  step — **Let recipients import a copy** (off by default, listing the
  files that would travel) and **Link expires after** (only the lifetimes
  the deployment accepts) — and mints nothing until **Create link**. Then
  three observable states: spinner (in-flight), error banner (with
  Try-again button), or success panel (share URL + copy-to-clipboard +
  Open-in-new-tab link + expiry timestamp). The share URL is the absolute form
  `${location.origin}/#/shared/{token}` — the backend returns the
  path-only suffix and the frontend prepends `location.origin`.
* **Shared inspect view** — `components/shared/SharedInspectView.tsx`.
  Mounted at app-root by a top-level branch in `App.tsx` when the URL
  hash matches `#/shared/{token}`. Renders read-only: pipeline
  metadata, the six-row audit-readiness panel served verbatim from the
  frozen blob, and the rendered YAML. The composer chat panel, run
  controls, and edit affordances are deliberately absent. On a link that
  allows import it shows the files that come with it and **Import a copy
  into my workspace**, which navigates to the new session on success and
  otherwise names the reason it was refused (for a plugin-policy refusal, the
  component and why its plugin is unavailable). After a refusal a retry
  cannot change (400, 403, 422) the button stays disabled until the page is
  reloaded.
* **Narrative results panel** —
  `components/composer/NarrativeResults.tsx`, conditionally rendered
  by `InlineRunResults` when `useNarrativeMode().narrativeMode` is
  true. Surfaces the plugin-emitted `summary` field; the tabular
  `RunOutputsPanel` remains visible alongside.

The hash-router extension (`useSharedToken` + `useHashRouter` guards)
ensures the shared-route URL is preserved across the entire shared-view
lifecycle. The session router will not mutate the hash while
`#/shared/*` is live; navigating away (via the "Return to my
workspace" link) returns control to the regular session router.

## References

* ADR: [docs/architecture/adr/022-shareable-reviews.md](../architecture/adr/022-shareable-reviews.md)
* Historical Phase 6A/6B implementation plans are preserved in git history or
  maintainer-local archives.
