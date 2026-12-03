# ELSPETH 0.8.20 remote desktop API

Use the public API to build a desktop client that uploads files, reviews Composer proposals, runs workflows and retrieves results. The [PDF workflow example](#pdf-workflow-example) uses 23 HTTP operations. The [endpoint index](#additional-http-calls) lists the other 116 operations in the 0.8.20 OpenAPI schema, grouped by feature. The troubleshooting section also covers the run WebSocket and the operator metrics endpoint.

Send requests to the deployment’s HTTPS origin. Read the request and response models at `GET /openapi.json`. For authenticated HTTP calls, send the access token in the `Authorization` header using the `Bearer` scheme. Keep the client-generated Composer operation ID to follow the authoring turn. Use the run ID returned by execution to follow the workflow. These IDs identify different processes and use different progress streams. [Identity provider guide](../../../guides/identity-providers.md)

## Troubleshooting and live progress

In this table, `S` stands for `/api/sessions/{session_id}`, `O` for `S/operations/{operation_id}`, and `R` for `/api/runs/{run_id}`.

| Desktop action | Request | What to display or do |
| --- | --- | --- |
| Check connectivity and availability | `GET /api/health`, `GET /api/ready`, `GET /api/system/status` | Liveness, readiness with named checks (200 or 503), then Composer/provider, plugin-policy and tutorial status. These are public. A successful readiness probe alone does not establish that a particular model turn will succeed. |
| Find work after reopening the app | `GET /api/sessions/_active`, `GET S/composer-progress`, `GET S/runs` | The first lists the caller's in-flight Composer requests. The second gives the session's current phase and timestamp. The third lists execution attempts newest first. For a saved operation ID, read its snapshot directly. |
| Observe an authoring turn | `GET O/stream`, then `GET O` | Use bearer-authenticated HTTP with `Accept: text/event-stream`. Decode `status`, `progress`, `heartbeat` and `terminal` frames. Sequence numbers are local to the connection. Fetch the snapshot for the actual result or error. On a stream interruption, poll the same operation using `poll_after_ms`. |
| Diagnose an authoring failure | `GET S/operations?limit=50` or `GET S/operations?operation_id={id}` | This collection contains retained **failures**. Follow `next_cursor` for another page. Exact-ID lookup takes neither limit nor cursor. Keep the snapshot's failure code, diagnostic ID and request ID when supplied. |
| Inspect model and tool activity | `GET S/messages?include_llm_audit=true&include_tool_rows=true&limit=100&offset=0` | Shows LLM-call metadata, planner attempts, tool rows and end-of-turn advisor review evidence alongside the conversation. Check the `X-Elspeth-End-Review-Rows-Omitted` header. For refused calls add `include_rejection_reasons=true` with tool rows enabled. `include_raw_content=true` opts into stored pre-synthesis assistant text. These flags trigger audited access. |
| Inspect one tool call in detail | `GET S/diagnostic-evidence?limit=1&offset=0` | Session-owner read with an access record. Page by offset, with 1–5 evidence records per request. Match `operation_id`, `tool_call_id` and `evidence_id`. Arguments, wire arguments and results have individual retention/filtering dispositions. Fetch this view on explicit inspection because it can include private workflow content. |
| Explain card or review state | `GET S/proposal-events`, `GET S/interpretations`, `GET S/audit-readiness`, `GET S/audit-readiness/explain` | Read proposal history, interpretation records, readiness checks and the narrative explaining them. The interpretation prompt endpoint returns the text for a specific review card. |
| Watch execution live | `POST R/ws-ticket`, then `wss://{host}/ws/runs/{run_id}?ticket={ticket}&after_sequence=0` | Send bearer auth to the ticket endpoint. URL-encode the one-use ticket. Handle `progress` and per-row `error` events while execution continues. Terminal events are `completed`, `failed` and `cancelled`. Retain the last processed `event_sequence` and get a fresh ticket on reconnect. |
| Recover execution status | `GET R`, then `GET R/results` once terminal | Status includes timestamps, cancellation state and error. Results give terminal accounting and discard summary. After an ambiguous execute response, inspect session runs before starting another execution. |
| Investigate a failure, discard or stall | `GET R/diagnostics?limit=50` | Bounded Landscape snapshot with node states by token, operation records, discard reasons, artifacts, latest activity and `failure_detail` when available. Limit is 1–100. Show `preview_truncated`, total token and discard counts. Tokens here track pipeline rows and lineage. A 503 with `run_diagnostics_audit_unavailable` means evidence could not be read. |
| Ask for an explanation | `POST R/diagnostics/evaluate?limit=50` | Optional, rate-limited **model call** on a bounded snapshot. No request body. Returns a timestamped explanation and a working view with headline, evidence, meaning and next steps. Invoke on user request. |
| Verify what was written | `GET R/outputs`, then `GET R/outputs/{artifact_id}/preview` or `/content` | The manifest includes the full list of sink artifacts, current availability and content hashes. The diagnostics artifact preview is capped at 20. Verify downloaded bytes against the manifest. |
| Retrieve run provenance | `GET S/runs/{run_id}/audit-story` | Read the source hash, plugin versions, LLM-call count and cache information for the selected run. For an authorized approver's cross-session view, use `GET /api/workflow/audit-view` and respect its scope and truncation flag. |

For support, capture the timestamp, method, path template, HTTP status, `X-Request-ID`, `X-Elspeth-Instance` and the applicable session, operation, revision or run IDs. Keep ticket URLs, credentials and private evidence out of routine client logs. On run-socket close 1006 or 4503, back off and reconnect with a new ticket and the last processed sequence. On 1000 or 1011 with no terminal event, read run status over HTTP. Surface 4001 as an authentication failure and 4004 as an unavailable run.

### Inspect an existing session

Set `BASE` to the HTTPS origin, `SID`, `OP` and `RUN` to IDs belonging to the signed-in user, and `AUTH_FILE` to a private file containing their bearer authorization header. Each request below observes existing work.

```bash
curl -fsS -H @"$AUTH_FILE" "$BASE/api/sessions/$SID/operations/$OP"
curl -fsSN -H @"$AUTH_FILE" -H 'Accept: text/event-stream' "$BASE/api/sessions/$SID/operations/$OP/stream"
curl -fsS -H @"$AUTH_FILE" "$BASE/api/sessions/$SID/messages?include_llm_audit=true&include_tool_rows=true"
curl -fsS -H @"$AUTH_FILE" "$BASE/api/runs/$RUN/diagnostics?limit=5"
curl -fsS -H @"$AUTH_FILE" "$BASE/api/sessions/$SID/runs/$RUN/audit-story"
```

### Deployment telemetry

`GET /metrics` serves aggregate Prometheus text when the operator configures a dedicated scrape bearer. It returns 404 when unconfigured, 401 for a missing or invalid scrape credential when configured, and 503 on collection failure. Keep this credential in the monitoring service. An ordinary desktop user can retrieve their own run diagnostics with their existing login.

Use the request ID to find service logs in the operator’s logging system. Query the deployment’s observability backend for exported traces, and use Landscape tooling for deeper audit inspection. [Telemetry and audit guide](../../../guides/telemetry.md)

## PDF workflow example

This example uses local sign-in, a PDF text extraction workflow and a model that summarizes each page. It requires a pipeline user, an available Composer provider and access to the required plugins. Expand `S` to `/api/sessions/{session_id}` and `R` to `/api/runs/{run_id}`.

| Requests in order | Client action |
| --- | --- |
| `POST /api/auth/login`, `GET /api/auth/me`, `POST /api/sessions` | Sign in with the user’s credentials, verify the returned identity and create a session. Keep the session ID. |
| `POST S/blobs`, `GET S/blobs/{blob_id}/content` | Upload the PDF as the multipart part named `file`. Verify the downloaded bytes against the upload and its `content_hash`. |
| `POST S/state/yaml`, `PATCH S/composer/preferences` | Import the PDF extraction workflow, bind its source to the uploaded blob and bind its output files. Select `explicit_approve` to review proposed changes. |
| `POST S/messages`, `GET S/operations/{operation_id}` | Request the summarizer with the imported state ID and a fresh operation UUID. After HTTP 202, poll the operation until it completes or fails. |
| `GET S/proposals?status=pending`, `POST S/proposals/{proposal_id}/accept` | Show the proposed model step, connections and failure handling. Accept the selected proposal after review. |
| `GET S/interpretations?status=pending`, `GET S/interpretations/{event_id}/prompt`, `POST S/interpretations/{event_id}/resolve` | Display the prompt. When the user accepts it as drafted, send `choice=accepted_as_drafted` and the displayed snapshot’s `anchor` as `reviewed_anchor`. |
| `GET S/state/head`, `GET S/state`, `POST S/validate?state_id={state_id}`, `POST S/execute?state_id={state_id}` | Validate and execute the reviewed revision. If HTTP 428 requests acknowledgement of model calls, display their scope and resubmit with the returned token only after confirmation. HTTP 202 supplies the run ID. |
| `GET R`, `GET R/results`, `GET R/outputs`, `GET R/outputs/{artifact_id}/content`, `POST /api/auth/logout` | Poll for completion, inspect the terminal accounting and download the output listed in the manifest. Verify the content hash and summary before signing out. |

## Additional HTTP calls

These operations complement the PDF workflow example. Query parameters appear by name. Access depends on session ownership, role and deployment policy. Consult the deployment’s OpenAPI schema for request models and the troubleshooting section for streaming and download behavior.

### Connection, login and account recovery

Check auth configuration at startup. Registration depends on server policy. For SSO, open the start URL in the browser, allow the identity provider to call the callback and exchange the returned handoff.

| Method and path | Desktop action | Query parameters |
| --- | --- | --- |
| `POST /api/auth/register` | Register | — |
| `POST /api/auth/verify-email` | Verify an email address | — |
| `POST /api/auth/token` | Refresh the access token | — |
| `GET /api/auth/config` | Read sign-in settings | — |
| `GET /api/auth/sso/start` | Start SSO | — |
| `GET /api/auth/sso/callback` | Receive the SSO callback | — |
| `POST /api/auth/sso/complete` | Complete SSO | — |
| `GET /api/health` | Check service health | — |
| `GET /api/ready` | Check service readiness | — |
| `GET /api/system/status` | Read system status | — |

### Catalog and plugin selection

Fetch effective policy and plugin schemas when constructing an editor or explaining why a choice is unavailable.

| Method and path | Desktop action | Query parameters |
| --- | --- | --- |
| `GET /api/catalog/sources` | List sources | — |
| `GET /api/catalog/transforms` | List transforms | — |
| `GET /api/catalog/sinks` | List sinks | — |
| `GET /api/catalog/policy` | Read the plugin policy | — |
| `GET /api/catalog/{plugin_type}/{name}/schema` | Read a plugin schema | — |

### Sessions, revisions and preferences

Use session history for the workspace and revision history for undo or export. Deleting a session archives one with durable history and deletes an eligible empty-history session together with its files.

| Method and path | Desktop action | Query parameters |
| --- | --- | --- |
| `GET /api/sessions` | List sessions | `limit`, `offset`, `include_archived` |
| `GET /api/sessions/{session_id}` | Read session details | — |
| `PATCH /api/sessions/{session_id}` | Update session | — |
| `DELETE /api/sessions/{session_id}` | Archive or delete session | — |
| `POST /api/sessions/{session_id}/fork` | Fork from a message | — |
| `GET /api/sessions/{session_id}/composer/preferences` | Get Composer preferences | — |
| `GET /api/sessions/{session_id}/state/versions` | Get state versions | `limit`, `offset` |
| `POST /api/sessions/{session_id}/state/revert` | Revert state | — |
| `GET /api/sessions/{session_id}/state/yaml` | Export workflow YAML | — |
| `GET /api/composer-preferences` | Read user preferences | — |
| `PATCH /api/composer-preferences` | Update user preferences | — |

### Composer, cards and authoring diagnostics

Operation cancellation targets an authoring turn. A run has a separate cancellation endpoint.

| Method and path | Desktop action | Query parameters |
| --- | --- | --- |
| `GET /api/sessions/_active` | List active Composer requests | — |
| `GET /api/sessions/{session_id}/composer-progress` | Get Composer progress | — |
| `GET /api/sessions/{session_id}/proposal-events` | List proposal events | — |
| `POST /api/sessions/{session_id}/proposals/{proposal_id}/reject` | Reject composition proposal | — |
| `POST /api/sessions/{session_id}/recompose` | Recompose | — |
| `GET /api/sessions/{session_id}/operations` | List retained Composer failures | `limit`, `cursor`, `operation_id` |
| `POST /api/sessions/{session_id}/operations/{operation_id}/cancel` | Cancel Composer operation | — |
| `GET /api/sessions/{session_id}/operations/{operation_id}/stream` | Stream Composer events (SSE) | — |
| `GET /api/sessions/{session_id}/diagnostic-evidence` | Read diagnostic evidence | `limit`, `offset` |
| `GET /api/sessions/{session_id}/messages` | Get messages | `limit`, `offset`, `include_llm_audit`, `include_raw_content`, `include_tool_rows`, `include_rejection_reasons` |
| `POST /api/sessions/{session_id}/interpretations/opt_out` | Opt out of interpretations | — |
| `GET /api/sessions/{session_id}/interpretations/opt_out_summary` | Read the opt-out summary | — |

### Files and secrets

Session blobs have metadata and content endpoints. The secrets list exposes metadata. Offer user-secret management according to the deployment setting.

| Method and path | Desktop action | Query parameters |
| --- | --- | --- |
| `GET /api/sessions/{session_id}/blobs` | List blobs | `limit`, `offset` |
| `POST /api/sessions/{session_id}/blobs/inline` | Create inline blob | — |
| `GET /api/sessions/{session_id}/blobs/{blob_id}` | Get blob metadata | — |
| `DELETE /api/sessions/{session_id}/blobs/{blob_id}` | Delete blob | — |
| `GET /api/sessions/{session_id}/blobs/{blob_id}/preview` | Preview blob content | `limit` |
| `PUT /api/sessions/{session_id}/blobs/{blob_id}/prompt-text` | Save prompt text | — |
| `GET /api/secrets` | List secrets | — |
| `POST /api/secrets` | Store a secret | — |
| `DELETE /api/secrets/{name}` | Delete secret | — |
| `POST /api/secrets/{name}/validate` | Validate secret | — |

### Execution, outputs and audit readiness

Use the session run list to find the run ID and the output manifest to find an artifact ID.

| Method and path | Desktop action | Query parameters |
| --- | --- | --- |
| `GET /api/sessions/{session_id}/runs` | List session runs | — |
| `GET /api/sessions/{session_id}/runs/{run_id}/audit-story` | Read the run audit story | — |
| `GET /api/runs/{run_id}/diagnostics` | Get run diagnostics | `limit` |
| `POST /api/runs/{run_id}/diagnostics/evaluate` | Evaluate run diagnostics | `limit` |
| `POST /api/runs/{run_id}/cancel` | Cancel run | — |
| `GET /api/runs/{run_id}/outputs/{artifact_id}/preview` | Preview an output artifact | — |
| `POST /api/runs/{run_id}/ws-ticket` | Issue a WebSocket ticket | — |
| `GET /api/sessions/{session_id}/audit-readiness` | Read audit readiness | — |
| `GET /api/sessions/{session_id}/audit-readiness/explain` | Explain audit readiness | — |

### Sharing and publication

Shared links carry a capability. Use the response and file choices to determine what the recipient may inspect or import. Library curation actions require their respective permissions.

| Method and path | Desktop action | Query parameters |
| --- | --- | --- |
| `POST /api/sessions/{session_id}/library/publish` | Publish entry | — |
| `GET /api/library` | List entries | `view` |
| `POST /api/library/{entry_id}/accept` | Accept entry | — |
| `POST /api/library/{entry_id}/reject` | Reject entry | — |
| `POST /api/library/{entry_id}/deprecate` | Deprecate entry | — |
| `POST /api/library/{entry_id}/recall` | Recall entry | — |
| `POST /api/library/{entry_id}/fork` | Fork entry | — |
| `POST /api/sessions/{session_id}/mark-ready-for-review` | Mark ready for review | — |
| `GET /api/sessions/{session_id}/shareable-link` | Get a shareable link | — |
| `GET /api/sessions/{session_id}/shareable-files` | Get shareable files | — |
| `GET /api/sessions/shared/{token}` | Inspect shared snapshot | — |
| `POST /api/sessions/shared/{token}/import` | Import shared pipeline | — |

### Approvals, reviews, mailbox and quotas

These actions depend on the signed-in identity, its workflow relationships and the revision under review.

| Method and path | Desktop action | Query parameters |
| --- | --- | --- |
| `GET /api/workflow/quota/me` | Read the current user’s quota | — |
| `GET /api/workflow/quota/identities/{identity_id}` | Read an identity’s quota | — |
| `POST /api/workflow/quota/identities/{identity_id}` | Set identity quota | — |
| `POST /api/workflow/quota/identities/{identity_id}/revoke` | Revoke identity quota | — |
| `POST /api/sessions/{session_id}/approvals` | Request approval | — |
| `GET /api/approvals/inbox` | List incoming approvals | — |
| `GET /api/approvals/sent` | List sent approvals | — |
| `POST /api/approvals/{approval_id}/decide` | Decide an approval request | — |
| `POST /api/approvals/{approval_id}/withdraw` | Withdraw an approval request | — |
| `GET /api/workflow/inspect/{session_id}/{state_id}` | Inspect workflow state | — |
| `GET /api/workflow/audit-view` | Workflow audit view | — |
| `POST /api/sessions/{session_id}/reviews` | Request review | — |
| `GET /api/reviews/inbox` | List incoming review requests | — |
| `POST /api/reviews/{request_id}/attest` | Attest review | — |
| `POST /api/reviews/{request_id}/cancel` | Cancel review | — |
| `GET /api/workflow/mailbox/summary` | Mailbox summary | — |
| `GET /api/workflow/mailbox/inbox` | Mailbox inbox | — |
| `GET /api/workflow/mailbox/sent` | Mailbox sent | — |
| `GET /api/workflow/mailbox/approvers` | Mailbox approvers | — |
| `POST /api/workflow/mailbox/{approval_id}/seen` | Mark a mailbox item as seen | — |

### People and identity administration

A signed-in user can read their own people capabilities. Use those flags to decide which directory, local-account and identity-management actions to offer.

| Method and path | Desktop action | Query parameters |
| --- | --- | --- |
| `GET /api/auth/admin/users` | List users | — |
| `POST /api/auth/admin/users` | Create user | — |
| `POST /api/auth/admin/users/{user_id}/reset-password` | Reset password | — |
| `DELETE /api/auth/admin/users/{user_id}` | Delete user | — |
| `GET /api/auth/admin/identities` | List identities | `access_state`, `limit`, `offset` |
| `POST /api/auth/admin/identities` | Pre-provision an identity | — |
| `POST /api/auth/admin/identities/purge-pending` | Purge pending identities | — |
| `POST /api/auth/admin/identities/{identity_id}/activate` | Activate identity | — |
| `POST /api/auth/admin/identities/{identity_id}/enable` | Enable identity | — |
| `POST /api/auth/admin/identities/{identity_id}/disable` | Disable identity | — |
| `GET /api/auth/admin/roles` | List roles | `identity_id`, `include_revoked`, `limit`, `offset` |
| `POST /api/auth/admin/roles` | Grant role | — |
| `POST /api/auth/admin/roles/{role_id}/revoke` | Revoke role | — |
| `GET /api/auth/admin/relationships` | List relationships | `identity_id`, `include_revoked`, `limit`, `offset` |
| `POST /api/auth/admin/relationships` | Assert relationship | — |
| `POST /api/auth/admin/relationships/{relationship_id}/revoke` | Revoke relationship | — |
| `GET /api/auth/admin/people/capabilities` | Read capabilities | — |
| `GET /api/auth/admin/people/labels` | Read labels | `identity_id` |
| `GET /api/auth/admin/people/identity/{identity_id}` | Look up a person by identity | — |
| `GET /api/auth/admin/people/local/{username}` | Look up a local account | — |
| `GET /api/auth/admin/people` | List people | `q`, `status`, `provider`, `type`, `limit`, `offset` |

### Tutorial

These calls support clients that offer the guided tutorial.

| Method and path | Desktop action | Query parameters |
| --- | --- | --- |
| `GET /api/tutorial/{session_id}/sample` | Get tutorial sample | — |
| `GET /api/tutorial/{session_id}/readiness` | Get readiness | — |
| `POST /api/tutorial/run` | Run tutorial | — |
| `POST /api/tutorial/cancel` | Cancel tutorial | — |
| `DELETE /api/tutorial/orphans` | Delete abandoned tutorial sessions | — |
| `POST /api/tutorial/abandon` | Report tutorial abandonment | — |
