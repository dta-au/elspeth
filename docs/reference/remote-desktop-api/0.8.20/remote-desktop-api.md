# ELSPETH 0.8.20 remote desktop API

Use the public API to upload a PDF, review a Composer proposal, run the approved workflow and download its results. The [PDF workflow example](#pdf-workflow-example) follows that sequence. The [endpoint index](#additional-http-calls) covers additional desktop features. Look up individual requests and responses in the [call reference](#call-reference).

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
| Recover execution status | `GET R`, then `GET R/results` once terminal | Results give terminal accounting and discard summary. If the launch response is lost, mark its outcome unknown. Inspect session runs. Two launches of the same revision can look alike. Automatic resubmission can start a second run. |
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

### Run the example

The [runnable example](pdf-workflow/README.md) includes a one-page PDF, the starting workflow and a Python client that sends requests with curl. From the guide directory, run the command below with the deployment’s HTTPS origin. Enter local credentials at the prompts.

```sh
python3 pdf-workflow/replay.py "$ELSPETH_ORIGIN"
```

The starting YAML defines the source named `documents` and the sinks named `results` and `failures`. Construct the body for `POST S/state/yaml` by substituting the YAML file contents and the ID from the upload response.

```json
{
  "yaml": "<contents of input-workflow.yaml>",
  "source_blob_rows": {"documents": {"blob_ids": ["<uploaded blob id>"]}},
  "sink_path_bindings": {
    "results": {"path": {"folder": "outputs", "relative_path": "results.jsonl"}},
    "failures": {"path": {"folder": "outputs", "relative_path": "failures.jsonl"}}
  }
}
```

The client asks Composer to add a page summarizer and waits for the operation to complete. Present each pending decision to the user before submitting its body. Substitute values from the exact revision, proposal or prompt snapshot on display.

| Request | JSON body |
| --- | --- |
| Submit a Composer message | `{"operation_id":"<fresh UUID>","state_id":"<imported state id>","content":"<instruction from replay.py>"}` |
| Accept an incremental proposal | `{}` |
| Accept a canonical pipeline draft | `{"draft_hash":"<pipeline_metadata.draft_hash>"}` |
| Accept a live prompt as drafted | `{"choice":"accepted_as_drafted","reviewed_anchor":"<snapshot anchor>"}` |
| Acknowledge the displayed fanout after HTTP 428 | `{"fanout_ack_token":"<detail.fanout_guard.ack_token>"}` |

After execution the client checks that the JSONL row refers to the uploaded PDF, reproduces its page text and summarizes the kickoff as Thursday at 10 AM. The exact sentence can vary.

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

## Call reference

Each section describes one wire operation. All path arguments are required. Query and JSON fields marked optional may be omitted. A nullable field can explicitly contain JSON null. Named nested types refer to models in the deployment’s OpenAPI schema. Array responses contain zero or more items. Unless an entry lists a body, send the request without one.

Use a user bearer token for signed-in calls. Sign-in discovery, local login, registration and verification, browser SSO entry and exchange, health, readiness and system status support clients without an existing bearer token. Session and run access depends on ownership and pipeline permissions. Directory, governance and administration operations enforce their own role and scope checks. For errors, retain the HTTP status, structured detail when present and the response’s request ID.

### Plugin catalog

#### `GET /api/catalog/sources`

**Behaviour.** List the source plugins visible to the signed-in user. Use a returned name to fetch its configuration schema.

**Arguments.**

No path or query parameters, or request body.

**Return values.** HTTP 200 · JSON array of objects. Each item uses the [`PluginSummary`](#pluginsummary) fields.

#### `GET /api/catalog/transforms`

**Behaviour.** List the transforms available to this user when building a workflow.

**Arguments.**

No path or query parameters, or request body.

**Return values.** HTTP 200 · JSON array of objects. Each item uses the [`PluginSummary`](#pluginsummary) fields.

#### `GET /api/catalog/sinks`

**Behaviour.** List the output plugins available to this user. Fetch a sink’s schema before building its settings form.

**Arguments.**

No path or query parameters, or request body.

**Return values.** HTTP 200 · JSON array of objects. Each item uses the [`PluginSummary`](#pluginsummary) fields.

#### `GET /api/catalog/policy`

**Behaviour.** Read the effective plugin policy for the current principal, including available plugins, capabilities and controls.

**Arguments.**

No path or query parameters, or request body.

**Return values.** HTTP 200 · JSON object.

| Response field | Type or allowed values |
| --- | --- |
| `principal_scope` | string |
| `snapshot_fingerprint` | string |
| `policy_hash` | string |
| `available_plugin_ids` | array of string |
| `capability_groups` | array of `PluginPolicyCapabilityGroup` |
| `selections` | array of `PluginPolicySelection` |
| `control_modes` | array of `PluginPolicyControlMode` |

#### `GET /api/catalog/{plugin_type}/{name}/schema`

**Behaviour.** Read a visible plugin’s input schema, configuration hints and secret requirements. Use the catalog collection name in the URL. The response identifies the plugin type in the singular.

**Arguments.**

| Location | Argument | Type and constraints |
| --- | --- | --- |
| Path | `plugin_type` | one of `sources`, `transforms` or `sinks` |
| Path | `name` | the plugin name returned by that collection |

**Return values.** HTTP 200 · JSON object.

| Response field | Type or allowed values |
| --- | --- |
| `name` | string |
| `plugin_type` | `source` / `transform` / `sink` |
| `description` | string |
| `json_schema` | object |
| `knob_schema` | object |
| `usage_when_not_to_use` | string or null |
| `composer_hints` | array of string |
| `secret_requirements` | array of `PluginSecretRequirement` |
| `web_config_authority` | `user_configurable` / `user_configurable_with_policy` / `operator_profiled` |
| `policy_capabilities` | array of `CapabilityDeclaration` |
| `aggregation_output_modes` | array of `transform` / `passthrough` |

### Sign-in and identity

#### `POST /api/auth/login`

**Behaviour.** Sign in to a local account. Retain the returned access token for authenticated calls. SSO deployments use the browser handoff instead.

**Arguments.**

| Location | Argument | Type and constraints |
| --- | --- | --- |
| JSON body | `username` | string, ≤256 chars |
| JSON body | `password` | string |

**Return values.** HTTP 200 · JSON object.

| Response field | Type or allowed values |
| --- | --- |
| `access_token` | string |
| `token_type` | string |

#### `POST /api/auth/register`

**Behaviour.** Create a local account when registration is open. If the deployment requires email verification, complete that step before expecting an access token.

**Arguments.**

| Location | Argument | Type and constraints |
| --- | --- | --- |
| JSON body | `username` | string, ≤256 chars |
| JSON body | `password` | string |
| JSON body | `display_name` | string |
| JSON body | `email` | string or null, optional |

Email is required when the registration mode is `email_verified`.

**Return values.** HTTP 200 JSON with `access_token` and `token_type` for immediate registration. HTTP 202 JSON with `status=verification_required` and `email` when verification is pending.

#### `POST /api/auth/verify-email`

**Behaviour.** Confirm a pending local registration with the emailed token and obtain a session token.

**Arguments.**

| Location | Argument | Type and constraints |
| --- | --- | --- |
| JSON body | `token` | string |

**Return values.** HTTP 200 · JSON object.

| Response field | Type or allowed values |
| --- | --- |
| `access_token` | string |
| `token_type` | string |

#### `POST /api/auth/token`

**Behaviour.** Present the current local access token as a bearer credential to obtain its successor. Replace the cached token on success.

**Arguments.**

Send the current access token in the Authorization header.

**Return values.** HTTP 200 · JSON object.

| Response field | Type or allowed values |
| --- | --- |
| `access_token` | string |
| `token_type` | string |

#### `POST /api/auth/logout`

**Behaviour.** Revoke the bearer token’s refresh family and end the login. Clear the client’s stored credential on success.

**Arguments.**

Send the current bearer token.

**Return values.** HTTP 204 with an empty body.

#### `GET /api/auth/config`

**Behaviour.** Discover the deployment’s authentication provider, SSO entry point and registration settings before displaying sign-in controls.

**Arguments.**

No path or query parameters, or request body.

**Return values.** HTTP 200 · JSON object.

| Response field | Type or allowed values |
| --- | --- |
| `provider` | `local` / `oidc` / `entra` / `vanguard` / `google` |
| `registration_mode` | string |
| `sso_start_url` | string or null |

#### `GET /api/auth/sso/start`

**Behaviour.** Open this route in the system browser to begin SSO. Keep the browser transaction cookie across the provider redirect.

**Arguments.**

No path or query parameters, or request body.

**Return values.** HTTP 302. Follow the provider URL in `Location` and retain the transaction `Set-Cookie` header in the browser.

#### `GET /api/auth/sso/callback`

**Behaviour.** The identity provider returns the browser here. The server checks the transaction and redirects the browser to the configured client callback with a handoff code or an error.

**Arguments.**

Query — `code` and `state` on success, or `error` on provider refusal. The browser must return the transaction cookie.

**Return values.** HTTP 302 to the configured client callback. The URL fragment carries a one-use `code` or an `error`. The response clears the transaction cookie.

#### `POST /api/auth/sso/complete`

**Behaviour.** Exchange the one-use handoff code from the callback fragment for a bearer access token.

**Arguments.**

| Location | Argument | Type and constraints |
| --- | --- | --- |
| JSON body | `code` | string, ≥1 chars, ≤128 chars |

**Return values.** HTTP 200 · JSON object.

| Response field | Type or allowed values |
| --- | --- |
| `access_token` | string |
| `token_type` | string |

#### `GET /api/auth/me`

**Behaviour.** Read the profile associated with the current bearer token. Use the returned identity to scope cached sessions and pending operations.

**Arguments.**

No path or query parameters, or request body.

**Return values.** HTTP 200 · JSON object.

| Response field | Type or allowed values |
| --- | --- |
| `user_id` | string |
| `username` | string |
| `display_name` | string or null |
| `email` | string or null |
| `groups` | array of string |
| `dev_admin` | boolean |

### Local account administration

#### `GET /api/auth/admin/users`

**Behaviour.** List the local accounts available to the local-account administrator.

**Arguments.**

No path or query parameters, or request body.

**Return values.** HTTP 200 · JSON object.

| Response field | Type or allowed values |
| --- | --- |
| `users` | array of `UserSummary` |

#### `POST /api/auth/admin/users`

**Behaviour.** Create a local account and present the generated password to the intended recipient.

**Arguments.**

| Location | Argument | Type and constraints |
| --- | --- | --- |
| JSON body | `username` | string, ≤256 chars |
| JSON body | `display_name` | string |
| JSON body | `email` | string or null, optional |

**Return values.** HTTP 201 · JSON object.

| Response field | Type or allowed values |
| --- | --- |
| `user_id` | string |
| `password` | string |

#### `POST /api/auth/admin/users/{user_id}/reset-password`

**Behaviour.** Generate a replacement password for the selected local account. Treat the response as a credential.

**Arguments.**

| Location | Argument | Type and constraints |
| --- | --- | --- |
| Path | `user_id` | string |

**Return values.** HTTP 200 · JSON object.

| Response field | Type or allowed values |
| --- | --- |
| `user_id` | string |
| `password` | string |

#### `DELETE /api/auth/admin/users/{user_id}`

**Behaviour.** Remove the selected local account and supply the reason for the administrative action.

**Arguments.**

| Location | Argument | Type and constraints |
| --- | --- | --- |
| Path | `user_id` | string |
| JSON body | `reason` | string, ≥1 chars, ≤480 chars |

**Return values.** HTTP 204 with an empty body.

### Identity administration

#### `GET /api/auth/admin/identities`

**Behaviour.** List identities by access state. The default view is the pending admission queue.

**Arguments.**

| Location | Argument | Type and constraints |
| --- | --- | --- |
| Query | `access_state` | `pending` / `active` / `disabled`, optional, default `pending` |
| Query | `limit` | integer, optional, ≥1, ≤200, default `50` |
| Query | `offset` | integer, optional, ≥0, default `0` |

**Return values.** HTTP 200 · JSON object.

| Response field | Type or allowed values |
| --- | --- |
| `identities` | array of `IdentityView` |
| `access_state` | `pending` / `active` / `disabled` |
| `limit` | integer |
| `offset` | integer |
| `active_human_admin_count` | integer |

#### `POST /api/auth/admin/identities`

**Behaviour.** Create an identity and assign its initial access before the person signs in through the configured provider.

**Arguments.**

| Location | Argument | Type and constraints |
| --- | --- | --- |
| JSON body | `on_behalf_of` | string or null, optional |
| JSON body | `console_request_id` | string or null, optional |
| JSON body | `provider` | `local` / `oidc` / `entra` / `vanguard` / `google` / `service` |
| JSON body | `subject` | string, ≥1 chars, ≤512 chars |
| JSON body | `username` | string or null, optional |
| JSON body | `organisation_id` | string or null, optional |
| JSON body | `role` | `user` / `approver` / `reviewer` / `none` |
| JSON body | `note` | string, ≥1 chars, ≤512 chars |

**Return values.** HTTP 201 · JSON object.

| Response field | Type or allowed values |
| --- | --- |
| `identity` | `IdentityView` |
| `role` | `RoleView` or null |
| `quota_written` | boolean |

#### `POST /api/auth/admin/identities/purge-pending`

**Behaviour.** Remove one bounded batch of never-activated identities eligible under the configured retention policy.

**Arguments.**

| Location | Argument | Type and constraints |
| --- | --- | --- |
| JSON body | `on_behalf_of` | string or null, optional |
| JSON body | `console_request_id` | string or null, optional |

**Return values.** HTTP 200 · JSON object.

| Response field | Type or allowed values |
| --- | --- |
| `batch_id` | string |
| `retention_days` | integer |
| `deleted_identity_ids` | array of string |
| `deleted_count` | integer |
| `has_more` | boolean |

#### `POST /api/auth/admin/identities/{identity_id}/activate`

**Behaviour.** Admit a pending identity and grant its initial role. Inspect the returned identity and role together.

**Arguments.**

| Location | Argument | Type and constraints |
| --- | --- | --- |
| Path | `identity_id` | string |
| JSON body | `on_behalf_of` | string or null, optional |
| JSON body | `console_request_id` | string or null, optional |
| JSON body | `role` | `user` / `approver` / `reviewer` / `none` |
| JSON body | `note` | string, ≥1 chars, ≤512 chars |

**Return values.** HTTP 200 · JSON object.

| Response field | Type or allowed values |
| --- | --- |
| `identity` | `IdentityView` |
| `role` | `RoleView` or null |
| `quota_written` | boolean |

#### `POST /api/auth/admin/identities/{identity_id}/enable`

**Behaviour.** Restore access for a disabled identity.

**Arguments.**

| Location | Argument | Type and constraints |
| --- | --- | --- |
| Path | `identity_id` | string |
| JSON body | `on_behalf_of` | string or null, optional |
| JSON body | `console_request_id` | string or null, optional |
| JSON body | `note` | string, ≥1 chars, ≤512 chars |

**Return values.** HTTP 200 · JSON object.

| Response field | Type or allowed values |
| --- | --- |
| `identity_id` | string |
| `provider` | `local` / `oidc` / `entra` / `vanguard` / `google` / `service` |
| `kind` | `human` / `service` |
| `subject` | string |
| `organisation_id` | string or null |
| `access_state` | `pending` / `active` / `disabled` |
| `username` | string or null |
| `display_name` | string or null |
| `email` | string or null |
| `first_seen_at` | timestamp |
| `last_login_at` | timestamp or null |
| `pre_provisioned_at` | timestamp or null |
| `activated_at` | timestamp or null |
| `activated_by_identity_id` | string or null |
| `disabled_at` | timestamp or null |
| `disabled_by_identity_id` | string or null |
| `disable_reason` | string or null |

#### `POST /api/auth/admin/identities/{identity_id}/disable`

**Behaviour.** Disable access for the selected identity. The service refuses self-disablement and disabling the last active human administrator.

**Arguments.**

| Location | Argument | Type and constraints |
| --- | --- | --- |
| Path | `identity_id` | string |
| JSON body | `on_behalf_of` | string or null, optional |
| JSON body | `console_request_id` | string or null, optional |
| JSON body | `reason` | string, ≥1 chars, ≤512 chars |

**Return values.** HTTP 200 · JSON object.

| Response field | Type or allowed values |
| --- | --- |
| `identity` | `IdentityView` |
| `revoked_relationship_ids` | array of string |

#### `GET /api/auth/admin/roles`

**Behaviour.** Inspect role grants, optionally including revoked grants or filtering by identity.

**Arguments.**

| Location | Argument | Type and constraints |
| --- | --- | --- |
| Query | `identity_id` | string or null, optional |
| Query | `include_revoked` | boolean, optional, default `false` |
| Query | `limit` | integer, optional, ≥1, ≤200, default `50` |
| Query | `offset` | integer, optional, ≥0, default `0` |

**Return values.** HTTP 200 · JSON object.

| Response field | Type or allowed values |
| --- | --- |
| `roles` | array of `RoleView` |
| `limit` | integer |
| `offset` | integer |

#### `POST /api/auth/admin/roles`

**Behaviour.** Grant a role with optional scope and expiry. Administrators can grant roles. Approvers have a narrower delegated curator-grant operation.

**Arguments.**

| Location | Argument | Type and constraints |
| --- | --- | --- |
| JSON body | `on_behalf_of` | string or null, optional |
| JSON body | `console_request_id` | string or null, optional |
| JSON body | `identity_id` | string, ≥1 chars, ≤64 chars |
| JSON body | `role` | `admin` / `approver` / `reviewer` / `user` / `curator` / `auditor` / `oversight` |
| JSON body | `scope` | string or null, optional |
| JSON body | `expires_at` | timestamp or null, optional |
| JSON body | `note` | string or null, optional |

**Return values.** HTTP 201 · JSON object. The response uses the [`RoleView`](#roleview) fields.

#### `POST /api/auth/admin/roles/{role_id}/revoke`

**Behaviour.** Revoke a specific grant using its role record ID. Other grants are separate records.

**Arguments.**

| Location | Argument | Type and constraints |
| --- | --- | --- |
| Path | `role_id` | string |
| JSON body | `on_behalf_of` | string or null, optional |
| JSON body | `console_request_id` | string or null, optional |
| JSON body | `note` | string or null, optional |

**Return values.** HTTP 200 · JSON object. The response uses the [`RoleView`](#roleview) fields.

#### `GET /api/auth/admin/relationships`

**Behaviour.** List oversight relationships visible to identity administration. Use the identity filter to restrict the result.

**Arguments.**

| Location | Argument | Type and constraints |
| --- | --- | --- |
| Query | `identity_id` | string or null, optional |
| Query | `include_revoked` | boolean, optional, default `false` |
| Query | `limit` | integer, optional, ≥1, ≤200, default `50` |
| Query | `offset` | integer, optional, ≥0, default `0` |

**Return values.** HTTP 200 · JSON object.

| Response field | Type or allowed values |
| --- | --- |
| `relationships` | array of `RelationshipView` |
| `limit` | integer |
| `offset` | integer |

#### `POST /api/auth/admin/relationships`

**Behaviour.** Record a directional oversight relationship from one identity to another.

**Arguments.**

| Location | Argument | Type and constraints |
| --- | --- | --- |
| JSON body | `on_behalf_of` | string or null, optional |
| JSON body | `console_request_id` | string or null, optional |
| JSON body | `from_identity_id` | string, ≥1 chars, ≤64 chars |
| JSON body | `to_identity_id` | string, ≥1 chars, ≤64 chars |
| JSON body | `relationship_type` | `approver` |
| JSON body | `effective_from` | timestamp or null, optional |
| JSON body | `effective_until` | timestamp or null, optional |
| JSON body | `note` | string or null, optional |

**Return values.** HTTP 201 · JSON object. The response uses the [`RelationshipView`](#relationshipview) fields.

#### `POST /api/auth/admin/relationships/{relationship_id}/revoke`

**Behaviour.** Revoke the selected oversight relationship and return its resulting state.

**Arguments.**

| Location | Argument | Type and constraints |
| --- | --- | --- |
| Path | `relationship_id` | string |
| JSON body | `on_behalf_of` | string or null, optional |
| JSON body | `console_request_id` | string or null, optional |
| JSON body | `note` | string or null, optional |

**Return values.** HTTP 200 · JSON object. The response uses the [`RelationshipView`](#relationshipview) fields.

### People directory

#### `GET /api/auth/admin/people/capabilities`

**Behaviour.** Read the signed-in user’s own directory and administration capabilities before displaying controls.

**Arguments.**

No path or query parameters, or request body.

**Return values.** HTTP 200 · JSON object.

| Response field | Type or allowed values |
| --- | --- |
| `identity_admin` | boolean |
| `local_accounts` | boolean |
| `auth_provider` | `local` / `oidc` / `entra` / `vanguard` / `google` |
| `quotas_enabled` | boolean |
| `self_identity_id` | string |
| `self_username` | string |

#### `GET /api/auth/admin/people/labels`

**Behaviour.** Resolve display labels for a batch of identity IDs, including identities outside the current directory page. Repeat the query key for multiple values.

**Arguments.**

| Location | Argument | Type and constraints |
| --- | --- | --- |
| Query | `identity_id` | array of string, ≥1 items, ≤50 items |

**Return values.** HTTP 200 · JSON object.

| Response field | Type or allowed values |
| --- | --- |
| `labels` | array of `PersonLabel` |

#### `GET /api/auth/admin/people/identity/{identity_id}`

**Behaviour.** Look up one directory record by identity ID under the caller’s directory permissions.

**Arguments.**

| Location | Argument | Type and constraints |
| --- | --- | --- |
| Path | `identity_id` | string |

**Return values.** HTTP 200 · JSON object.

| Response field | Type or allowed values |
| --- | --- |
| `person` | `IdentityPerson` or `LocalAccountPerson` |
| `capabilities` | `PeopleCapabilities` |

#### `GET /api/auth/admin/people/local/{username}`

**Behaviour.** Look up a local directory record by username. URL-encode the username as one path segment.

**Arguments.**

| Location | Argument | Type and constraints |
| --- | --- | --- |
| Path | `username` | string |

**Return values.** HTTP 200 · JSON object.

| Response field | Type or allowed values |
| --- | --- |
| `person` | `IdentityPerson` or `LocalAccountPerson` |
| `capabilities` | `PeopleCapabilities` |

#### `GET /api/auth/admin/people`

**Behaviour.** Search and filter the people directory under the caller’s capabilities. Use limit and offset to traverse results.

**Arguments.**

| Location | Argument | Type and constraints |
| --- | --- | --- |
| Query | `q` | string or null, optional |
| Query | `status` | `all` / `pending` / `active` / `disabled` / `not_set_up`, optional, default `all` |
| Query | `provider` | `local` / `oidc` / `entra` / `vanguard` / `google` / `service` or null, optional |
| Query | `type` | `people` / `service` / `all`, optional, default `people` |
| Query | `limit` | integer, optional, ≥1, ≤100, default `50` |
| Query | `offset` | integer, optional, ≥0, default `0` |

**Return values.** HTTP 200 · JSON object.

| Response field | Type or allowed values |
| --- | --- |
| `people` | array of `IdentityPerson` or `LocalAccountPerson` |
| `limit` | integer |
| `offset` | integer |
| `has_more` | boolean |
| `capabilities` | `PeopleCapabilities` |
| `active_human_admin_count` | integer or null |

### Workflow quotas

#### `GET /api/workflow/quota/me`

**Behaviour.** Read the quota assigned to the signed-in identity for the governed workflow.

**Arguments.**

No path or query parameters, or request body.

**Return values.** HTTP 200 · JSON object. The response uses the [`IdentityQuotaView`](#identityquotaview) fields.

#### `GET /api/workflow/quota/identities/{identity_id}`

**Behaviour.** Inspect the quota for the selected identity under quota-management permissions.

**Arguments.**

| Location | Argument | Type and constraints |
| --- | --- | --- |
| Path | `identity_id` | string |

**Return values.** HTTP 200 · JSON object. The response uses the [`IdentityQuotaView`](#identityquotaview) fields.

#### `POST /api/workflow/quota/identities/{identity_id}`

**Behaviour.** Set the identity’s daily token quota or storage quota in bytes. Supply a positive integer up to 2⁵³ − 1 as a JSON number. Use an ASCII decimal string for larger quantities, up to 2⁶³ − 1.

**Arguments.**

| Location | Argument | Type and constraints |
| --- | --- | --- |
| Path | `identity_id` | string |
| JSON body | `dimension` | `tokens` / `storage` |
| JSON body | `value` | integer or string |
| JSON body | `on_behalf_of` | string or null, optional |
| JSON body | `console_request_id` | string or null, optional |

**Return values.** HTTP 200 · JSON object. The response uses the [`IdentityQuotaView`](#identityquotaview) fields.

#### `POST /api/workflow/quota/identities/{identity_id}/revoke`

**Behaviour.** Revoke the identity’s quota policy and read the effective quotas after the change. This action applies to the identity as a whole.

**Arguments.**

| Location | Argument | Type and constraints |
| --- | --- | --- |
| Path | `identity_id` | string |
| JSON body | `on_behalf_of` | string or null, optional |
| JSON body | `console_request_id` | string or null, optional |

**Return values.** HTTP 200 · JSON object. The response uses the [`IdentityQuotaView`](#identityquotaview) fields.

### Approvals

#### `POST /api/sessions/{session_id}/approvals`

**Behaviour.** Send the selected workflow revision to the named approver with the supplied request details.

**Arguments.**

| Location | Argument | Type and constraints |
| --- | --- | --- |
| Path | `session_id` | UUID |
| JSON body | `state_id` | UUID or null, optional |
| JSON body | `approver_identity_id` | string, ≥1 chars, ≤64 chars |
| JSON body | `note` | string or null, optional |

**Return values.** HTTP 201 · JSON object. The response uses the [`ApprovalView`](#approvalview) fields.

#### `GET /api/approvals/inbox`

**Behaviour.** List approval requests addressed to the signed-in approver.

**Arguments.**

No path or query parameters, or request body.

**Return values.** HTTP 200 · JSON object.

| Response field | Type or allowed values |
| --- | --- |
| `approvals` | array of `ApprovalView` |

#### `GET /api/approvals/sent`

**Behaviour.** List approval requests submitted by the current identity.

**Arguments.**

No path or query parameters, or request body.

**Return values.** HTTP 200 · JSON object.

| Response field | Type or allowed values |
| --- | --- |
| `approvals` | array of `ApprovalView` |

#### `POST /api/approvals/{approval_id}/decide`

**Behaviour.** Record the approver’s decision on the named request. Read the updated approval before enabling further actions.

**Arguments.**

| Location | Argument | Type and constraints |
| --- | --- | --- |
| Path | `approval_id` | string |
| JSON body | `decision` | `approved` / `rejected` |
| JSON body | `note` | string or null, optional |

**Return values.** HTTP 200 · JSON object. The response uses the [`ApprovalView`](#approvalview) fields.

#### `POST /api/approvals/{approval_id}/withdraw`

**Behaviour.** Withdraw a previously submitted approval request while its current state permits withdrawal.

**Arguments.**

| Location | Argument | Type and constraints |
| --- | --- | --- |
| Path | `approval_id` | string |

**Return values.** HTTP 200 · JSON object. The response uses the [`ApprovalView`](#approvalview) fields.

### Workflow inspection

#### `GET /api/workflow/inspect/{session_id}/{state_id}`

**Behaviour.** Read the authorized snapshot, YAML and attestations for one revision. The server records access to the inspection.

**Arguments.**

| Location | Argument | Type and constraints |
| --- | --- | --- |
| Path | `session_id` | UUID |
| Path | `state_id` | UUID |

**Return values.** HTTP 200 · JSON object.

| Response field | Type or allowed values |
| --- | --- |
| `session_id` | string |
| `state_id` | string |
| `access_log_id` | string |
| `composition_snapshot` | `CompositionStateResponse` |
| `yaml` | string |
| `attestations` | array of `ReviewAttestationView` |

#### `GET /api/workflow/audit-view`

**Behaviour.** Read the caller’s scoped view of workflow runs, approvals, attestations and authentication events. Inspect the truncation flag before treating the view as complete.

**Arguments.**

No path or query parameters, or request body.

**Return values.** HTTP 200 · JSON object.

| Response field | Type or allowed values |
| --- | --- |
| `identity_ids` | array of string |
| `truncated` | boolean |
| `runs` | array of `AuditViewRun` |
| `approvals` | array of `AuditViewApproval` |
| `attestations` | array of `AuditViewAttestation` |
| `auth_events` | array of `AuditViewAuthEvent` |

### Reviews

#### `POST /api/sessions/{session_id}/reviews`

**Behaviour.** Request review of a specific session revision by the selected reviewer.

**Arguments.**

| Location | Argument | Type and constraints |
| --- | --- | --- |
| Path | `session_id` | UUID |
| JSON body | `state_id` | string, ≥1 chars, ≤64 chars |
| JSON body | `reviewer_identity_id` | string or null, optional |
| JSON body | `note` | string or null, optional |

**Return values.** HTTP 201 · JSON object. The response uses the [`ReviewRequestView`](#reviewrequestview) fields.

#### `GET /api/reviews/inbox`

**Behaviour.** List review requests addressed to the signed-in reviewer.

**Arguments.**

No path or query parameters, or request body.

**Return values.** HTTP 200 · JSON object.

| Response field | Type or allowed values |
| --- | --- |
| `requests` | array of `ReviewRequestView` |

#### `POST /api/reviews/{request_id}/attest`

**Behaviour.** Record the reviewer’s verdict for the requested revision and its snapshot digest.

**Arguments.**

| Location | Argument | Type and constraints |
| --- | --- | --- |
| Path | `request_id` | string |
| JSON body | `verdict` | `signed_off` / `changes_requested` / `withdrawn` |
| JSON body | `note` | string or null, optional |

**Return values.** HTTP 201 · JSON object.

| Response field | Type or allowed values |
| --- | --- |
| `attestation_id` | string |
| `session_id` | string |
| `state_id` | string |
| `payload_digest` | string |
| `reviewer_identity_id` | string |
| `author_identity_id` | string |
| `attested_at` | timestamp |
| `verdict` | `signed_off` / `changes_requested` / `withdrawn` |
| `note` | string or null |

#### `POST /api/reviews/{request_id}/cancel`

**Behaviour.** Cancel a review request while it remains eligible for cancellation.

**Arguments.**

| Location | Argument | Type and constraints |
| --- | --- | --- |
| Path | `request_id` | string |

**Return values.** HTTP 200 · JSON object. The response uses the [`ReviewRequestView`](#reviewrequestview) fields.

### Workflow library

#### `POST /api/sessions/{session_id}/library/publish`

**Behaviour.** Submit a session workflow revision for library curation.

**Arguments.**

| Location | Argument | Type and constraints |
| --- | --- | --- |
| Path | `session_id` | UUID |
| JSON body | `title` | string, ≥1 chars, ≤200 chars |

**Return values.** HTTP 201 · JSON object. The response uses the [`LibraryEntryView`](#libraryentryview) fields.

#### `GET /api/library`

**Behaviour.** Browse accepted entries, the caller’s published entries or the curator queue according to the requested view and permissions.

**Arguments.**

| Location | Argument | Type and constraints |
| --- | --- | --- |
| Query | `view` | `accepted` / `queue` / `mine`, optional, default `accepted` |

**Return values.** HTTP 200 · JSON object.

| Response field | Type or allowed values |
| --- | --- |
| `view` | `accepted` / `queue` / `mine` |
| `entries` | array of `LibraryEntryView` |

#### `POST /api/library/{entry_id}/accept`

**Behaviour.** Accept a submitted entry through library curation.

**Arguments.**

| Location | Argument | Type and constraints |
| --- | --- | --- |
| Path | `entry_id` | string |
| JSON body | `note` | string or null, optional |

**Return values.** HTTP 200 · JSON object. The response uses the [`LibraryEntryView`](#libraryentryview) fields.

#### `POST /api/library/{entry_id}/reject`

**Behaviour.** Record the curator’s rejection of a submitted library entry.

**Arguments.**

| Location | Argument | Type and constraints |
| --- | --- | --- |
| Path | `entry_id` | string |
| JSON body | `note` | string or null, optional |

**Return values.** HTTP 200 · JSON object. The response uses the [`LibraryEntryView`](#libraryentryview) fields.

#### `POST /api/library/{entry_id}/deprecate`

**Behaviour.** Mark an eligible library entry as deprecated and record the curator’s decision.

**Arguments.**

| Location | Argument | Type and constraints |
| --- | --- | --- |
| Path | `entry_id` | string |
| JSON body | `note` | string or null, optional |

**Return values.** HTTP 200 · JSON object. The response uses the [`LibraryEntryView`](#libraryentryview) fields.

#### `POST /api/library/{entry_id}/recall`

**Behaviour.** Recall an eligible entry from the library and record its updated publication state.

**Arguments.**

| Location | Argument | Type and constraints |
| --- | --- | --- |
| Path | `entry_id` | string |
| JSON body | `note` | string or null, optional |

**Return values.** HTTP 200 · JSON object. The response uses the [`LibraryEntryView`](#libraryentryview) fields.

#### `POST /api/library/{entry_id}/fork`

**Behaviour.** Create a new session from an eligible library entry for independent use.

**Arguments.**

| Location | Argument | Type and constraints |
| --- | --- | --- |
| Path | `entry_id` | string |

**Return values.** HTTP 201 · JSON object.

| Response field | Type or allowed values |
| --- | --- |
| `session_id` | UUID |
| `state_id` | string |

### Mailbox

#### `GET /api/workflow/mailbox/summary`

**Behaviour.** Read mailbox counts for the signed-in identity to populate notification indicators.

**Arguments.**

No path or query parameters, or request body.

**Return values.** HTTP 200 · JSON object.

| Response field | Type or allowed values |
| --- | --- |
| `governance` | `on` / `off` |
| `roles` | array of `admin` / `approver` / `reviewer` / `user` / `curator` / `auditor` / `oversight` |
| `approvals_to_decide` | integer |
| `reviews_to_attest` | integer |
| `decisions_unseen` | integer |

#### `GET /api/workflow/mailbox/inbox`

**Behaviour.** Read incoming workflow approval items and their mailbox state.

**Arguments.**

No path or query parameters, or request body.

**Return values.** HTTP 200 · JSON object.

| Response field | Type or allowed values |
| --- | --- |
| `approvals` | array of `ApprovalView` |
| `reviews` | array of `ReviewRequestView` |

#### `GET /api/workflow/mailbox/sent`

**Behaviour.** Read outgoing workflow approval items for the signed-in identity.

**Arguments.**

No path or query parameters, or request body.

**Return values.** HTTP 200 · JSON object.

| Response field | Type or allowed values |
| --- | --- |
| `approvals` | array of `ApprovalView` |
| `reviews` | array of `ReviewSentView` |

#### `GET /api/workflow/mailbox/approvers`

**Behaviour.** Read the directory of eligible approvers to populate the approval recipient picker.

**Arguments.**

No path or query parameters, or request body.

**Return values.** HTTP 200 · JSON object.

| Response field | Type or allowed values |
| --- | --- |
| `approvers` | array of `ApproverEntry` |
| `suggested_identity_ids` | array of string |

#### `POST /api/workflow/mailbox/{approval_id}/seen`

**Behaviour.** Mark a mailbox approval item as seen. This updates read state independently of an approval decision.

**Arguments.**

| Location | Argument | Type and constraints |
| --- | --- | --- |
| Path | `approval_id` | string |

**Return values.** HTTP 200 · JSON object. The response uses the [`ApprovalView`](#approvalview) fields.

### Sessions and Composer

#### `POST /api/sessions`

**Behaviour.** Create a workspace owned by the signed-in user. Retain its ID for subsequent blob, Composer and run calls.

**Arguments.**

| Location | Argument | Type and constraints |
| --- | --- | --- |
| JSON body | `title` | string or null, optional |

**Return values.** HTTP 201 · JSON object. The response uses the [`SessionResponse`](#sessionresponse) fields.

#### `GET /api/sessions`

**Behaviour.** Page through the caller’s sessions. Archived sessions are excluded unless requested.

**Arguments.**

| Location | Argument | Type and constraints |
| --- | --- | --- |
| Query | `limit` | integer, optional, ≥1, ≤200, default `50` |
| Query | `offset` | integer, optional, ≥0, default `0` |
| Query | `include_archived` | boolean, optional, default `false` |

**Return values.** HTTP 200 · JSON array of objects. Each item uses the [`SessionResponse`](#sessionresponse) fields.

#### `GET /api/sessions/_active`

**Behaviour.** List in-flight Composer requests for the current user across their sessions.

**Arguments.**

No path or query parameters, or request body.

**Return values.** HTTP 200 · JSON array of objects. Each item uses the [`ComposerProgressSnapshot`](#composerprogresssnapshot) fields.

#### `GET /api/sessions/{session_id}`

**Behaviour.** Read metadata for one owned session, including its title and lifecycle information.

**Arguments.**

| Location | Argument | Type and constraints |
| --- | --- | --- |
| Path | `session_id` | UUID |

**Return values.** HTTP 200 · JSON object. The response uses the [`SessionResponse`](#sessionresponse) fields.

#### `PATCH /api/sessions/{session_id}`

**Behaviour.** Update the session’s display metadata and use the returned record to refresh the workspace.

**Arguments.**

| Location | Argument | Type and constraints |
| --- | --- | --- |
| Path | `session_id` | UUID |
| JSON body | `title` | string, ≥1 chars |

**Return values.** HTTP 200 · JSON object. The response uses the [`SessionResponse`](#sessionresponse) fields.

#### `DELETE /api/sessions/{session_id}`

**Behaviour.** Archive a session with durable history or delete an eligible session and its files. An active run or in-progress fork or revert can return 409.

**Arguments.**

| Location | Argument | Type and constraints |
| --- | --- | --- |
| Path | `session_id` | UUID |

**Return values.** HTTP 204 with an empty body.

#### `POST /api/sessions/{session_id}/fork`

**Behaviour.** Create a separate session branching from a user message. Use the original operation ID and identical request when reconciling a retry.

**Arguments.**

| Location | Argument | Type and constraints |
| --- | --- | --- |
| Path | `session_id` | UUID |
| JSON body | `operation_id` | string, ≥36 chars, ≤36 chars |
| JSON body | `from_message_id` | UUID |
| JSON body | `new_message_content` | string, ≥1 chars |

**Return values.** HTTP 201 · JSON object.

| Response field | Type or allowed values |
| --- | --- |
| `session_id` | UUID |

#### `GET /api/sessions/{session_id}/composer-progress`

**Behaviour.** Read the latest session-level progress snapshot. For the durable outcome of a particular turn, read its operation record.

**Arguments.**

| Location | Argument | Type and constraints |
| --- | --- | --- |
| Path | `session_id` | UUID |

**Return values.** HTTP 200 · JSON object. The response uses the [`ComposerProgressSnapshot`](#composerprogresssnapshot) fields.

#### `GET /api/sessions/{session_id}/composer/preferences`

**Behaviour.** Read the preferences applied to Composer for this session.

**Arguments.**

| Location | Argument | Type and constraints |
| --- | --- | --- |
| Path | `session_id` | UUID |

**Return values.** HTTP 200 · JSON object. The response uses the [`ComposerPreferencesResponse`](#composerpreferencesresponse) fields.

#### `PATCH /api/sessions/{session_id}/composer/preferences`

**Behaviour.** Update the session’s Composer settings, including how proposals are reviewed.

**Arguments.**

| Location | Argument | Type and constraints |
| --- | --- | --- |
| Path | `session_id` | UUID |
| JSON body | `trust_mode` | `explicit_approve` / `auto_commit` |
| JSON body | `density_default` | `high` / `medium` / `low` |

**Return values.** HTTP 200 · JSON object. The response uses the [`ComposerPreferencesResponse`](#composerpreferencesresponse) fields.

#### `GET /api/sessions/{session_id}/state`

**Behaviour.** Read the current workflow graph. An empty session can return JSON null.

**Arguments.**

| Location | Argument | Type and constraints |
| --- | --- | --- |
| Path | `session_id` | UUID |

**Return values.** HTTP 200 · JSON object or JSON null. The response uses the [`CompositionStateResponse`](#compositionstateresponse) fields.

#### `GET /api/sessions/{session_id}/state/head`

**Behaviour.** Retrieve the identity of the current revision without downloading the graph. Use this value to pin a subsequent action.

**Arguments.**

| Location | Argument | Type and constraints |
| --- | --- | --- |
| Path | `session_id` | UUID |

**Return values.** HTTP 200 · JSON object.

| Response field | Type or allowed values |
| --- | --- |
| `state_id` | string or null |
| `version` | integer |

#### `GET /api/sessions/{session_id}/state/versions`

**Behaviour.** Page through the revision history for the owned session.

**Arguments.**

| Location | Argument | Type and constraints |
| --- | --- | --- |
| Path | `session_id` | UUID |
| Query | `limit` | integer, optional, ≥1, ≤200, default `50` |
| Query | `offset` | integer, optional, ≥0, default `0` |

**Return values.** HTTP 200 · JSON array of objects.

| Response field | Type or allowed values |
| --- | --- |
| `id` | string |
| `session_id` | string |
| `version` | integer |
| `sources` | map to `CompositionObject` or null |
| `nodes` | `CompositionObjectList` or null |
| `edges` | `CompositionObjectList` or null |
| `outputs` | `CompositionObjectList` or null |
| `metadata` | `CompositionObject` or null |
| `is_valid` | boolean |
| `validation_errors` | array of `CompositionValidationErrorResponse` or null |
| `validation_warnings` | array of `ValidationEntryResponse` or null |
| `validation_suggestions` | array of `ValidationEntryResponse` or null |
| `derived_from_state_id` | string or null |
| `created_at` | timestamp |
| `composer_meta` | `CompositionObject` or null |
| `plugin_policy_findings` | array of `PluginPolicyFindingResponse` |
| `is_milestone` | boolean |

#### `POST /api/sessions/{session_id}/state/revert`

**Behaviour.** Restore an earlier session revision as the current state. Preserve the original operation ID when retrying the same request.

**Arguments.**

| Location | Argument | Type and constraints |
| --- | --- | --- |
| Path | `session_id` | UUID |
| JSON body | `operation_id` | string, ≥36 chars, ≤36 chars |
| JSON body | `state_id` | UUID |

**Return values.** HTTP 200 · JSON object. The response uses the [`CompositionStateResponse`](#compositionstateresponse) fields.

#### `POST /api/sessions/{session_id}/state/yaml`

**Behaviour.** Import runtime YAML and bind referenced inputs and outputs to session-managed resources. Use the resulting revision for further edits.

**Arguments.**

| Location | Argument | Type and constraints |
| --- | --- | --- |
| Path | `session_id` | UUID |
| JSON body | `yaml` | string, ≥1 chars, ≤524288 chars |
| JSON body | `source_blob_ids` | map to string or null, optional |
| JSON body | `inline_blob_bindings` | map to `InlineBlobBindingRequest` or null, optional |
| JSON body | `source_blob_rows` | map to `SourceBlobRowsBindingRequest` or null, optional |
| JSON body | `sink_path_bindings` | map to map to `SinkPathBindingRequest` or null, optional |
| `InlineBlobBindingRequest` fields | `blob_id` | string |
| `InlineBlobBindingRequest` fields | `encoding` | `utf-8` / `utf-8-sig` / `utf-16` / `latin-1`, optional, default `utf-8` |
| `SourceBlobRowsBindingRequest` fields | `blob_ids` | array of string, ≥1 items |
| `SinkPathBindingRequest` fields | `folder` | `outputs` / `blobs` |
| `SinkPathBindingRequest` fields | `relative_path` | string, ≤1024 chars |

**Return values.** HTTP 200 · JSON object. The response uses the [`CompositionStateResponse`](#compositionstateresponse) fields.

#### `GET /api/sessions/{session_id}/state/yaml`

**Behaviour.** Validate the current composition for export and return its public YAML in a JSON response. The export records a completion event and can conflict with an active Composer turn.

**Arguments.**

| Location | Argument | Type and constraints |
| --- | --- | --- |
| Path | `session_id` | UUID |

**Return values.** HTTP 200 · JSON object.

| Response field | Type or allowed values |
| --- | --- |
| `yaml` | string |
| `redaction` | `StateYamlRedaction` |

#### `GET /api/sessions/{session_id}/proposals`

**Behaviour.** List the session’s proposed edits, optionally restricted to a decision state. Display the actual draft before accepting it.

**Arguments.**

| Location | Argument | Type and constraints |
| --- | --- | --- |
| Path | `session_id` | UUID |
| Query | `status` | `pending` / `committed` / `rejected` or null, optional |

**Return values.** HTTP 200 · JSON array of objects. Each item uses the [`CompositionProposalResponse`](#compositionproposalresponse) fields.

#### `GET /api/sessions/{session_id}/proposal-events`

**Behaviour.** Read the recorded lifecycle of proposals to explain earlier decisions or reconstruct a review timeline.

**Arguments.**

| Location | Argument | Type and constraints |
| --- | --- | --- |
| Path | `session_id` | UUID |

**Return values.** HTTP 200 · JSON array of objects.

| Response field | Type or allowed values |
| --- | --- |
| `id` | string |
| `session_id` | string |
| `proposal_id` | string or null |
| `event_type` | `proposal.created` / `proposal.accepted` / `proposal.rejected` / `trust_mode.changed` / `auto_commit.revoked` |
| `actor` | string |
| `payload` | `CompositionObject` |
| `created_at` | timestamp |

#### `POST /api/sessions/{session_id}/proposals/{proposal_id}/accept`

**Behaviour.** Display the pending proposal’s summary, rationale and changes. For a canonical pipeline proposal, retain the draft hash from the version shown to the user. After a successful decision, refresh the head.

**Arguments.**

| Location | Argument | Type and constraints |
| --- | --- | --- |
| Path | `session_id` | UUID |
| Path | `proposal_id` | UUID |
| JSON body | `draft_hash` | Required for a canonical pipeline proposal. Copy `pipeline_metadata.draft_hash` from the reviewed proposal. For an incremental proposal without `pipeline_metadata`, send an empty object or omit the body. |

**Return values.** HTTP 200 · JSON object. The response uses the [`CompositionProposalResponse`](#compositionproposalresponse) fields. A missing canonical draft hash returns 422. A mismatched hash or changed base can return 409. Refresh the proposal list and revision, then request a fresh review if the change is still needed.

#### `POST /api/sessions/{session_id}/proposals/{proposal_id}/reject`

**Behaviour.** Reject a proposed change and record the supplied reason.

**Arguments.**

| Location | Argument | Type and constraints |
| --- | --- | --- |
| Path | `session_id` | UUID |
| Path | `proposal_id` | UUID |
| JSON body | `reason` | string or null, optional |

**Return values.** HTTP 200 · JSON object. The response uses the [`CompositionProposalResponse`](#compositionproposalresponse) fields.

#### `POST /api/sessions/{session_id}/recompose`

**Behaviour.** Retry the targeted user message against the expected session head. Use a fresh operation ID for a new action and the same ID and body to reconcile the same submission. A competing operation can return 409.

**Arguments.**

| Location | Argument | Type and constraints |
| --- | --- | --- |
| Path | `session_id` | UUID |
| JSON body | `operation_id` | canonical UUID string |
| JSON body | `expected_user_message_id` | UUID |
| JSON body | `state_id` | UUID or null, optional |

**Return values.** HTTP 202 · JSON object. The response uses the [`ComposerOperationAcceptedResponse`](#composeroperationacceptedresponse) fields.

#### `GET /api/sessions/{session_id}/operations`

**Behaviour.** Read retained failures. Page using the returned cursor or look up one operation ID. Combining an exact lookup with pagination returns 422.

**Arguments.**

| Location | Argument | Type and constraints |
| --- | --- | --- |
| Path | `session_id` | UUID |
| Query | `limit` | integer or null, optional |
| Query | `cursor` | string or null, optional |
| Query | `operation_id` | UUID or null, optional |

The default page size is 50. Use `operation_id` on its own for exact lookup.

**Return values.** HTTP 200 · JSON object.

| Response field | Type or allowed values |
| --- | --- |
| `session_id` | UUID |
| `items` | array of `ComposerOperationFailureOutcome` |
| `next_cursor` | string or null |

#### `GET /api/sessions/{session_id}/operations/{operation_id}`

**Behaviour.** Poll the durable authoring operation. While it is queued or running, observe the suggested polling interval. On completion read the result, or inspect the structured error on failure.

**Arguments.**

| Location | Argument | Type and constraints |
| --- | --- | --- |
| Path | `session_id` | UUID |
| Path | `operation_id` | UUID |

**Return values.** HTTP 200 · JSON object. The response uses the [`ComposerOperationStatusResponse`](#composeroperationstatusresponse) fields.

#### `POST /api/sessions/{session_id}/operations/{operation_id}/cancel`

**Behaviour.** Request cancellation of a particular authoring turn. Poll its snapshot until terminal to determine the outcome.

**Arguments.**

| Location | Argument | Type and constraints |
| --- | --- | --- |
| Path | `session_id` | UUID |
| Path | `operation_id` | UUID |

**Return values.** HTTP 200 · JSON object. The response uses the [`ComposerOperationStatusResponse`](#composeroperationstatusresponse) fields.

#### `GET /api/sessions/{session_id}/operations/{operation_id}/stream`

**Behaviour.** Observe one Composer operation over authenticated server-sent events. Read the durable operation snapshot after a terminal frame or a lost stream.

**Arguments.**

| Location | Argument | Type and constraints |
| --- | --- | --- |
| Path | `session_id` | UUID |
| Path | `operation_id` | UUID |

Send a bearer Authorization header and request `text/event-stream`.

**Return values.** HTTP 200, `text/event-stream`. Event names are `status`, `progress`, `heartbeat`, `terminal`. JSON data includes `schema_version`, `session_id`, `operation_id`, `sequence`, `event` and a type-specific `payload` where applicable.

#### `GET /api/sessions/{session_id}/diagnostic-evidence`

**Behaviour.** Read a bounded page of private tool-call evidence. Access is recorded. Use operation and tool-call IDs to correlate records and respect each payload’s retention disposition.

**Arguments.**

| Location | Argument | Type and constraints |
| --- | --- | --- |
| Path | `session_id` | UUID |
| Query | `limit` | integer, optional, ≥1, ≤5, default `1` |
| Query | `offset` | integer, optional, ≥0, default `0` |

**Return values.** HTTP 200 · JSON array of objects.

| Response field | Type or allowed values |
| --- | --- |
| `message_id` | UUID |
| `created_at` | timestamp |
| `evidence` | `ComposerDiagnosticEvidence` |

#### `POST /api/sessions/{session_id}/messages`

**Behaviour.** Submit a user message for asynchronous Composer authoring. Save the operation ID before posting. Reusing it with a different body or encountering a competing turn can return 409.

**Arguments.**

| Location | Argument | Type and constraints |
| --- | --- | --- |
| Path | `session_id` | UUID |
| JSON body | `operation_id` | canonical UUID string |
| JSON body | `content` | visible text, up to 65,536 characters |
| JSON body | `state_id` | UUID or null, optional |

**Return values.** HTTP 202 · JSON object. The response uses the [`ComposerOperationAcceptedResponse`](#composeroperationacceptedresponse) fields.

#### `GET /api/sessions/{session_id}/messages`

**Behaviour.** Page through conversation history. Audit flags opt into model, raw-content or tool evidence and record access. Rejection reasons require tool rows. The audit view reports omitted end-review rows in the response header.

**Arguments.**

| Location | Argument | Type and constraints |
| --- | --- | --- |
| Path | `session_id` | UUID |
| Query | `limit` | integer, optional, ≥1, ≤500, default `100` |
| Query | `offset` | integer, optional, ≥0, default `0` |
| Query | `include_llm_audit` | boolean, optional, default `false` |
| Query | `include_raw_content` | boolean, optional, default `false` |
| Query | `include_tool_rows` | boolean, optional, default `false` |
| Query | `include_rejection_reasons` | boolean, optional, default `false` |

**Return values.** HTTP 200 · JSON array of objects.

| Response field | Type or allowed values |
| --- | --- |
| `id` | string |
| `operation_id` | string or null |
| `session_id` | string |
| `role` | string |
| `content` | string |
| `raw_content` | string or null |
| `segments` | array of `ChatMessageSegmentResponse` |
| `tool_calls` | `ToolCallList` or null |
| `created_at` | timestamp |
| `composition_state_id` | string or null |
| `tool_call_id` | string or null |
| `parent_assistant_id` | string or null |
| `sequence_no` | integer or null |
| `rejection` | `ToolRejectionResponse` or null |

#### `GET /api/sessions/{session_id}/runs`

**Behaviour.** List executions for the owned session, newest first. Use the ID from an entry to open its status, diagnostics and output manifest.

**Arguments.**

| Location | Argument | Type and constraints |
| --- | --- | --- |
| Path | `session_id` | UUID |

**Return values.** HTTP 200 · JSON array of objects.

| Response field | Type or allowed values |
| --- | --- |
| `id` | string |
| `session_id` | string |
| `status` | `pending` / `running` / `completed` / `completed_with_failures` / `failed` / `empty` / `cancelled` |
| `accounting` | `RunAccounting` or null |
| `accounting_corruption` | `RunAccountingCorruption` or null |
| `error` | string or null |
| `settlement` | `stopped_by_system` or null |
| `started_at` | timestamp |
| `finished_at` | timestamp or null |
| `composition_version` | integer |
| `discard_summary` | `DiscardSummary` or null |

#### `GET /api/sessions/{session_id}/runs/{run_id}/audit-story`

**Behaviour.** Read the selected run’s source hash, plugin versions, model-call count and cache provenance in its owning session.

**Arguments.**

| Location | Argument | Type and constraints |
| --- | --- | --- |
| Path | `session_id` | UUID |
| Path | `run_id` | UUID |

**Return values.** HTTP 200 · JSON object.

| Response field | Type or allowed values |
| --- | --- |
| `run_id` | string |
| `session_id` | string |
| `llm_call_count` | integer |
| `source_data_hash` | string |
| `started_at` | timestamp |
| `plugin_versions` | map to string |
| `seeded_from_cache` | boolean |
| `cache_key` | string or null |

#### `POST /api/sessions/{session_id}/interpretations/{event_id}/resolve`

**Behaviour.** Record a decision on a pending review card. For a prompt card send the anchor actually displayed. An amendment requires the amended value where supported.

**Arguments.**

| Location | Argument | Type and constraints |
| --- | --- | --- |
| Path | `session_id` | UUID |
| Path | `event_id` | UUID |
| JSON body | `choice` | `accepted_as_drafted` / `amended` |
| JSON body | `amended_value` | Required nonempty string for `amended` where supported. Omit for `accepted_as_drafted`. |
| JSON body | `reviewed_anchor` | Required for `llm_prompt_template`. Copy `anchor` from the live prompt snapshot shown to the user. Omit for other event kinds. |

**Return values.** HTTP 200 · JSON object with the resolved event and revision. A missing prompt anchor or an anchor for another card kind returns 422. A stale prompt returns 409. Reload the event and its snapshot and request a new decision. If there is no stored snapshot, ask Composer to surface the prompt again.

| Response field | Type or allowed values |
| --- | --- |
| `event` | `InterpretationEventResponse` |
| `new_state` | `CompositionStateResponse` |

#### `GET /api/sessions/{session_id}/interpretations/{event_id}/prompt`

**Behaviour.** Read the authored prompt surface, file bindings and snapshot anchor. Check whether it is a live review before offering approval.

**Arguments.**

| Location | Argument | Type and constraints |
| --- | --- | --- |
| Path | `session_id` | UUID |
| Path | `event_id` | UUID |

**Return values.** HTTP 200 JSON with `version`, `session_id`, `node_id`, `event_id`, `authored_surface`, `bindings`, `anchor`, `effective_artifact_hash`, `is_live_review`. HTTP 404 if there is no prompt snapshot.

#### `GET /api/sessions/{session_id}/interpretations`

**Behaviour.** List review cards for the session. Filter to pending events when restoring an approval screen.

**Arguments.**

| Location | Argument | Type and constraints |
| --- | --- | --- |
| Path | `session_id` | UUID |
| Query | `status` | `pending` / `all`, optional, default `all` |

**Return values.** HTTP 200 · JSON object.

| Response field | Type or allowed values |
| --- | --- |
| `events` | array of `InterpretationEventResponse` |

#### `POST /api/sessions/{session_id}/interpretations/opt_out`

**Behaviour.** Record the session’s interpretation-review opt-out. Repeating the operation returns the existing opt-out record.

**Arguments.**

| Location | Argument | Type and constraints |
| --- | --- | --- |
| Path | `session_id` | UUID |

**Return values.** HTTP 200 · JSON object.

| Response field | Type or allowed values |
| --- | --- |
| `session_id` | UUID |
| `interpretation_review_disabled` | boolean |
| `opted_out_at` | timestamp |

#### `GET /api/sessions/{session_id}/interpretations/opt_out_summary`

**Behaviour.** Read the session’s summary of interpretations affected by the opt-out decision.

**Arguments.**

| Location | Argument | Type and constraints |
| --- | --- | --- |
| Path | `session_id` | UUID |

**Return values.** HTTP 200 · JSON object.

| Response field | Type or allowed values |
| --- | --- |
| `events` | array of `InterpretationEventResponse` |

### User preferences

#### `GET /api/composer-preferences`

**Behaviour.** Read user-level Composer defaults independently of session-specific settings.

**Arguments.**

No path or query parameters, or request body.

**Return values.** HTTP 200 · JSON object. The response uses the [`ComposerPreferences`](#composerpreferences) fields.

#### `PATCH /api/composer-preferences`

**Behaviour.** Update the signed-in user’s Composer defaults.

**Arguments.**

| Location | Argument | Type and constraints |
| --- | --- | --- |
| JSON body | `freeform_intro_dismissed_at` | timestamp or null, optional |
| JSON body | `tutorial_completed_at` | timestamp or null, optional |
| JSON body | `tutorial_stage` | `build` / `run` / `audit` / `graduation` or null, optional |
| JSON body | `tutorial_session_id` | string or null, optional |
| JSON body | `tutorial_run_id` | string or null, optional |
| JSON body | `tutorial_source_data_hash` | string or null, optional |
| JSON body | `show_advanced` | boolean or null, optional |
| JSON body | `tutorial_completed_via` | `complete` / `skip` / `exit` or null, optional |

**Return values.** HTTP 200 · JSON object. The response uses the [`ComposerPreferences`](#composerpreferences) fields.

### Tutorial

#### `GET /api/tutorial/{session_id}/sample`

**Behaviour.** Read the public sample addresses associated with the owned tutorial session.

**Arguments.**

| Location | Argument | Type and constraints |
| --- | --- | --- |
| Path | `session_id` | UUID |

**Return values.** HTTP 200 · JSON object.

| Response field | Type or allowed values |
| --- | --- |
| `sample_urls` | tuple of string, string, string |

#### `GET /api/tutorial/{session_id}/readiness`

**Behaviour.** Check tutorial readiness for the selected session and retrieve its state identifier when available.

**Arguments.**

| Location | Argument | Type and constraints |
| --- | --- | --- |
| Path | `session_id` | UUID |

**Return values.** HTTP 200 · JSON object.

| Response field | Type or allowed values |
| --- | --- |
| `state_id` | UUID |

#### `POST /api/tutorial/run`

**Behaviour.** Run the tutorial pipeline for the supplied session and return its run identifier and output.

**Arguments.**

| Location | Argument | Type and constraints |
| --- | --- | --- |
| JSON body | `session_id` | UUID |

**Return values.** HTTP 200 · JSON object.

| Response field | Type or allowed values |
| --- | --- |
| `run_id` | string |
| `output` | `TutorialRunOutput` |

#### `POST /api/tutorial/cancel`

**Behaviour.** Request cancellation of the tutorial run associated with the supplied session.

**Arguments.**

| Location | Argument | Type and constraints |
| --- | --- | --- |
| JSON body | `session_id` | UUID |

**Return values.** HTTP 200 · JSON object.

| Response field | Type or allowed values |
| --- | --- |
| `cancelled` | boolean |

#### `DELETE /api/tutorial/orphans`

**Behaviour.** Clean up eligible orphaned tutorial sessions belonging to the current user and return the deletion count.

**Arguments.**

No path or query parameters, or request body.

**Return values.** HTTP 200 · JSON object.

| Response field | Type or allowed values |
| --- | --- |
| `deleted_count` | integer |

#### `POST /api/tutorial/abandon`

**Behaviour.** Report tutorial abandonment for telemetry. Use the cancellation endpoint to stop an actual run.

**Arguments.**

No path or query parameters, or request body.

**Return values.** HTTP 204 with an empty body.

### Session files

#### `POST /api/sessions/{session_id}/blobs`

**Behaviour.** Upload a file to the session. Use the returned blob ID to retrieve the file or bind it to a workflow source.

**Arguments.**

| Location | Argument | Type and constraints |
| --- | --- | --- |
| Path | `session_id` | UUID |
| Multipart form | `file` | Required. Send the raw bytes, filename and media type as a part of a `multipart/form-data` request. |

**Return values.** HTTP 201 · JSON object. Read `id` for the blob ID and `content_hash` for the digest to check after download. See [`BlobMetadataResponse`](#blobmetadataresponse) for all fields.

#### `GET /api/sessions/{session_id}/blobs`

**Behaviour.** Page through the owned session’s blobs, newest first.

**Arguments.**

| Location | Argument | Type and constraints |
| --- | --- | --- |
| Path | `session_id` | UUID |
| Query | `limit` | integer, optional, ≥1, ≤500, default `100` |
| Query | `offset` | integer, optional, ≥0, default `0` |

**Return values.** HTTP 200 · JSON array of objects. Each item uses the [`BlobMetadataResponse`](#blobmetadataresponse) fields.

#### `POST /api/sessions/{session_id}/blobs/inline`

**Behaviour.** Create a managed session blob from inline text, CSV or JSON-family content.

**Arguments.**

| Location | Argument | Type and constraints |
| --- | --- | --- |
| Path | `session_id` | UUID |
| JSON body | `filename` | string, ≥1 chars |
| JSON body | `content` | string |
| JSON body | `mime_type` | `text/csv` / `text/plain` / `application/json` / `application/x-jsonlines` / `application/jsonl` / `text/jsonl`, optional, default `text/plain` |

**Return values.** HTTP 201 · JSON object. The response uses the [`BlobMetadataResponse`](#blobmetadataresponse) fields.

#### `GET /api/sessions/{session_id}/blobs/{blob_id}`

**Behaviour.** Read the session blob’s state, size, type and digest before preview or download.

**Arguments.**

| Location | Argument | Type and constraints |
| --- | --- | --- |
| Path | `session_id` | UUID |
| Path | `blob_id` | UUID |

**Return values.** HTTP 200 · JSON object. The response uses the [`BlobMetadataResponse`](#blobmetadataresponse) fields.

#### `DELETE /api/sessions/{session_id}/blobs/{blob_id}`

**Behaviour.** Delete the session blob and its backing file, subject to lifecycle checks.

**Arguments.**

| Location | Argument | Type and constraints |
| --- | --- | --- |
| Path | `session_id` | UUID |
| Path | `blob_id` | UUID |

**Return values.** HTTP 204 with an empty body.

#### `GET /api/sessions/{session_id}/blobs/{blob_id}/content`

**Behaviour.** Download a ready blob and verify its bytes against the content digest. A blob in an incompatible state returns 409.

**Arguments.**

| Location | Argument | Type and constraints |
| --- | --- | --- |
| Path | `session_id` | UUID |
| Path | `blob_id` | UUID |

**Return values.** HTTP 200, raw bytes with the blob’s media type, an attachment filename in `Content-Disposition` and `X-Content-SHA256`.

#### `GET /api/sessions/{session_id}/blobs/{blob_id}/preview`

**Behaviour.** Read a bounded prefix of a ready blob for display. The limit is measured in bytes.

**Arguments.**

| Location | Argument | Type and constraints |
| --- | --- | --- |
| Path | `session_id` | UUID |
| Path | `blob_id` | UUID |
| Query | `limit` | integer, optional, ≥1, ≤50000, default `5000` |

**Return values.** HTTP 200, bytes with the stored media type. Read `X-Preview-Truncated` and `X-Preview-Limit` to interpret the prefix.

#### `PUT /api/sessions/{session_id}/blobs/{blob_id}/prompt-text`

**Behaviour.** Save changes to an existing bound prompt file. The owner’s save approves the new bytes.

**Arguments.**

| Location | Argument | Type and constraints |
| --- | --- | --- |
| Path | `session_id` | UUID |
| Path | `blob_id` | UUID |
| JSON body | `content` | string |
| JSON body | `expected_sha256` | string |
| JSON body | `node_id` | string |
| JSON body | `field_path` | string |

**Return values.** HTTP 200 · JSON object.

| Response field | Type or allowed values |
| --- | --- |
| `changed` | boolean |
| `content_sha256` | string |

### Secrets

#### `GET /api/secrets`

**Behaviour.** List visible user- and server-scoped secret references as metadata for a selector.

**Arguments.**

No path or query parameters, or request body.

**Return values.** HTTP 200 · JSON array of objects.

| Response field | Type or allowed values |
| --- | --- |
| `name` | string |
| `scope` | `user` / `server` / `org` |
| `available` | boolean |
| `source_kind` | string |
| `reason` | `fingerprint_resolver_not_configured` / `env_var_not_set` / `value_decryption_failed` or null |

#### `POST /api/secrets`

**Behaviour.** Store or replace a user-scoped secret when enabled by the deployment. Treat the input value as write-only.

**Arguments.**

| Location | Argument | Type and constraints |
| --- | --- | --- |
| JSON body | `name` | string, ≥1 chars, ≤256 chars |
| JSON body | `value` | string, ≥1 chars, ≤65536 chars |

**Return values.** HTTP 201 · JSON object.

| Response field | Type or allowed values |
| --- | --- |
| `name` | string |
| `scope` | `user` / `server` / `org` |

#### `DELETE /api/secrets/{name}`

**Behaviour.** Remove the named user-scoped secret. A missing secret can return 404.

**Arguments.**

| Location | Argument | Type and constraints |
| --- | --- | --- |
| Path | `name` | string |

**Return values.** HTTP 204 with an empty body.

#### `POST /api/secrets/{name}/validate`

**Behaviour.** Check whether a named secret reference resolves. An absent reference returns an availability result. Storage or decryption failures can return an error.

**Arguments.**

| Location | Argument | Type and constraints |
| --- | --- | --- |
| Path | `name` | string |

**Return values.** HTTP 200 · JSON object.

| Response field | Type or allowed values |
| --- | --- |
| `name` | string |
| `available` | boolean |

### Execution and results

#### `POST /api/sessions/{session_id}/validate`

**Behaviour.** Dry-run validation against the selected workflow revision. Inspect both validation errors and execution readiness.

**Arguments.**

| Location | Argument | Type and constraints |
| --- | --- | --- |
| Path | `session_id` | UUID |
| Query | `state_id` | UUID or null, optional |

**Return values.** HTTP 200 · JSON object.

| Response field | Type or allowed values |
| --- | --- |
| `is_valid` | boolean |
| `checks` | array of `ValidationCheck` |
| `errors` | array of `ValidationError` |
| `warnings` | array of `ValidationWarning` |
| `readiness` | `ValidationReadiness` |
| `semantic_contracts` | array of `SemanticEdgeContractResponse` |

#### `POST /api/sessions/{session_id}/execute`

**Behaviour.** Start a background run for the specified revision or current head. If 428 requests acknowledgement of fanout or secret use, display the reason and resubmit the reviewed revision with the required acknowledgement tokens.

**Arguments.**

| Location | Argument | Type and constraints |
| --- | --- | --- |
| Path | `session_id` | UUID |
| Query | `state_id` | UUID or null, optional |
| JSON body (optional) | `fanout_ack_token` | string or null, optional |
| JSON body (optional) | `secret_ack_token` | string or null, optional |

**Return values.** HTTP 202 JSON with `run_id` (string). Poll the run using this ID. HTTP 428 includes the acknowledgement details in `detail`. Release 0.8.20 has no client-supplied execution key. If the connection closes before receipt of a run ID, mark the outcome unknown and inspect `GET /api/sessions/{session_id}/runs`. Revision and timestamps alone cannot distinguish repeated launches. Require an explicit decision before launching again.

#### `GET /api/runs/{run_id}`

**Behaviour.** Read current execution status, cancellation state and available accounting. Poll only until the run settles.

**Arguments.**

| Location | Argument | Type and constraints |
| --- | --- | --- |
| Path | `run_id` | UUID |

**Return values.** HTTP 200 · JSON object.

| Response field | Type or allowed values |
| --- | --- |
| `run_id` | string |
| `status` | `pending` / `running` / `completed` / `completed_with_failures` / `failed` / `empty` / `cancelled` |
| `started_at` | timestamp or null |
| `finished_at` | timestamp or null |
| `accounting` | `RunAccounting` or null |
| `error` | string or null |
| `settlement` | `stopped_by_system` or null |
| `landscape_run_id` | string or null |
| `discard_summary` | `DiscardSummary` or null |
| `cancel_requested` | boolean |

#### `GET /api/runs/{run_id}/diagnostics`

**Behaviour.** Read bounded Landscape evidence for an owned run, including token lineage, node states, discards, artifacts and any focused failure detail. A 503 can indicate unavailable audit evidence.

**Arguments.**

| Location | Argument | Type and constraints |
| --- | --- | --- |
| Path | `run_id` | UUID |
| Query | `limit` | integer, optional, ≥1, ≤100, default `50` |

**Return values.** HTTP 200 · JSON object.

| Response field | Type or allowed values |
| --- | --- |
| `run_id` | string |
| `landscape_run_id` | string |
| `run_status` | `pending` / `running` / `completed` / `completed_with_failures` / `failed` / `empty` / `cancelled` |
| `cancel_requested` | boolean |
| `summary` | `RunDiagnosticSummary` |
| `tokens` | array of `RunDiagnosticToken` |
| `operations` | array of `RunDiagnosticOperation` |
| `artifacts` | array of `RunDiagnosticArtifact` |
| `discards` | array of `RunDiagnosticDiscard` |
| `failure_detail` | `RunDiagnosticFailureDetail` or null |

#### `POST /api/runs/{run_id}/diagnostics/evaluate`

**Behaviour.** Ask the configured model for a bounded explanation of the run diagnostics. This rate-limited action can incur provider charges.

**Arguments.**

| Location | Argument | Type and constraints |
| --- | --- | --- |
| Path | `run_id` | UUID |
| Query | `limit` | integer, optional, ≥1, ≤100, default `50` |

**Return values.** HTTP 200 · JSON object.

| Response field | Type or allowed values |
| --- | --- |
| `run_id` | string |
| `generated_at` | timestamp |
| `explanation` | string |
| `working_view` | `RunDiagnosticsWorkingView` |

#### `POST /api/runs/{run_id}/cancel`

**Behaviour.** Request cancellation of execution. Calling it on a terminal run is idempotent. Use the returned status and cancellation flag to update the display.

**Arguments.**

| Location | Argument | Type and constraints |
| --- | --- | --- |
| Path | `run_id` | UUID |

**Return values.** HTTP 200 JSON with `status` (run state) and `cancel_requested` (boolean).

#### `GET /api/runs/{run_id}/results`

**Behaviour.** Read terminal accounting, errors and discard totals. A run still in progress returns 409.

**Arguments.**

| Location | Argument | Type and constraints |
| --- | --- | --- |
| Path | `run_id` | UUID |

**Return values.** HTTP 200 · JSON object.

| Response field | Type or allowed values |
| --- | --- |
| `run_id` | string |
| `status` | `completed` / `completed_with_failures` / `failed` / `empty` / `cancelled` |
| `accounting` | `RunAccounting` or null |
| `landscape_run_id` | string or null |
| `error` | string or null |
| `discard_summary` | `DiscardSummary` or null |

#### `GET /api/runs/{run_id}/outputs`

**Behaviour.** Read the full sink artifact manifest, including availability and hashes. Select its artifact ID to preview or download.

**Arguments.**

| Location | Argument | Type and constraints |
| --- | --- | --- |
| Path | `run_id` | UUID |

**Return values.** HTTP 200 · JSON object.

| Response field | Type or allowed values |
| --- | --- |
| `run_id` | string |
| `landscape_run_id` | string |
| `artifacts` | array of `RunOutputArtifact` |

#### `GET /api/runs/{run_id}/outputs/{artifact_id}/content`

**Behaviour.** Download a verified artifact from the run. A single HTTP byte range is supported. An unsatisfiable range returns 416.

**Arguments.**

| Location | Argument | Type and constraints |
| --- | --- | --- |
| Path | `run_id` | UUID |
| Path | `artifact_id` | string |

Optional `Range` header for one byte range, such as `bytes=0-1023`.

**Return values.** HTTP 200 for the full file or 206 for a valid range, as `application/octet-stream`. Headers include `Content-Length`, `Content-Disposition` and `Accept-Ranges`. A partial response includes `Content-Range`.

#### `GET /api/runs/{run_id}/outputs/{artifact_id}/preview`

**Behaviour.** Read the beginning of a sink artifact as a structured preview. Use its truncation flag and full size to decide whether to download the file.

**Arguments.**

| Location | Argument | Type and constraints |
| --- | --- | --- |
| Path | `run_id` | UUID |
| Path | `artifact_id` | string |

**Return values.** HTTP 200 · JSON object.

| Response field | Type or allowed values |
| --- | --- |
| `artifact_id` | string |
| `content_type` | `text` / `csv` / `jsonl` / `json` / `binary` |
| `preview_text` | string |
| `truncated` | boolean |
| `total_size_bytes` | integer |
| `row_count_preview` | integer or null |

#### `POST /api/runs/{run_id}/ws-ticket`

**Behaviour.** Mint a short-lived single-use credential for one progress connection. Request a fresh ticket for each reconnect.

**Arguments.**

| Location | Argument | Type and constraints |
| --- | --- | --- |
| Path | `run_id` | UUID |

**Return values.** HTTP 200 · JSON object.

| Response field | Type or allowed values |
| --- | --- |
| `ticket` | string |
| `expires_at` | timestamp |

### Audit readiness

#### `GET /api/sessions/{session_id}/audit-readiness`

**Behaviour.** Read the session’s audit-readiness checks and validation state for the current composition.

**Arguments.**

| Location | Argument | Type and constraints |
| --- | --- | --- |
| Path | `session_id` | UUID |

**Return values.** HTTP 200 · JSON object.

| Response field | Type or allowed values |
| --- | --- |
| `session_id` | string |
| `composition_version` | integer |
| `checked_at` | timestamp |
| `rows` | array of `ReadinessRow` |
| `validation_result` | `ValidationResult` |
| `plugin_policy_readiness` | `PluginPolicyReadinessSnapshot` or null |

#### `GET /api/sessions/{session_id}/audit-readiness/explain`

**Behaviour.** Read the narrative explanation of the session’s audit-readiness checks.

**Arguments.**

| Location | Argument | Type and constraints |
| --- | --- | --- |
| Path | `session_id` | UUID |

**Return values.** HTTP 200 · JSON object.

| Response field | Type or allowed values |
| --- | --- |
| `session_id` | string |
| `composition_version` | integer |
| `narrative` | string |

### Shared workflows

#### `POST /api/sessions/{session_id}/mark-ready-for-review`

**Behaviour.** Validate the current composition and issue a signed share artifact. For an importable share, use the reviewed file manifest fingerprint. A changed file set or unready revision can return 409.

**Arguments.**

| Location | Argument | Type and constraints |
| --- | --- | --- |
| Path | `session_id` | UUID |
| JSON body (optional) | `allow_import` | boolean, optional, default `false` |
| JSON body (optional) | `lifetime_seconds` | `86400` / `604800` / `2592000` or null, optional |
| JSON body (optional) | `file_manifest_fingerprint` | string or null, optional |

**Return values.** HTTP 200 · JSON object.

| Response field | Type or allowed values |
| --- | --- |
| `token` | string |
| `share_url` | string |
| `expires_at` | timestamp |
| `payload_digest` | string |

#### `GET /api/sessions/{session_id}/shareable-link`

**Behaviour.** Issue a fresh link for an existing grant on the current revision within its recorded expiry. An expired grant requires marking the revision ready again.

**Arguments.**

| Location | Argument | Type and constraints |
| --- | --- | --- |
| Path | `session_id` | UUID |

**Return values.** HTTP 200 · JSON object.

| Response field | Type or allowed values |
| --- | --- |
| `token` | string |
| `share_url` | string |
| `expires_at` | timestamp |
| `state_id` | string |
| `payload_digest` | string |

#### `GET /api/sessions/{session_id}/shareable-files`

**Behaviour.** Preview the files and fingerprint that an importable share of the current revision would carry.

**Arguments.**

| Location | Argument | Type and constraints |
| --- | --- | --- |
| Path | `session_id` | UUID |

**Return values.** HTTP 200 · JSON object.

| Response field | Type or allowed values |
| --- | --- |
| `files` | array of `ShareableFileView` |
| `importable` | boolean |
| `not_importable_reason` | string or null |
| `max_lifetime_seconds` | integer |
| `manifest_fingerprint` | string or null |

#### `GET /api/sessions/shared/{token}`

**Behaviour.** Inspect the frozen shared snapshot as a signed-in recipient holding the link. Invalid or expired tokens return 401. A removed snapshot can return 404.

**Arguments.**

| Location | Argument | Type and constraints |
| --- | --- | --- |
| Path | `token` | string |

**Return values.** HTTP 200 · JSON object.

| Response field | Type or allowed values |
| --- | --- |
| `session_id` | string |
| `state_id` | string |
| `pipeline_metadata` | `PipelineMetadataResponse` |
| `composition_snapshot` | `CompositionStateResponse` |
| `yaml` | string |
| `audit_readiness` | `AuditReadinessSnapshot` |
| `created_by_user_id` | string |
| `created_by_username` | string |
| `created_at` | timestamp |
| `expires_at` | timestamp |
| `import_allowed` | boolean |
| `files` | array of `SharedFileSummary` |

#### `POST /api/sessions/shared/{token}/import`

**Behaviour.** Create a new owned session from an import-enabled share and its frozen files. Requires a signed-in pipeline user and the share token. A view-only grant returns 403.

**Arguments.**

| Location | Argument | Type and constraints |
| --- | --- | --- |
| Path | `token` | string |

**Return values.** HTTP 201 · JSON object.

| Response field | Type or allowed values |
| --- | --- |
| `session_id` | UUID |
| `state_id` | string |

### Service discovery and monitoring

#### `GET /api/health`

**Behaviour.** Check whether the web process responds. This public liveness probe is suitable for a connectivity check.

**Arguments.**

No path or query parameters, or request body.

**Return values.** HTTP 200 JSON with `status` set to `ok`.

#### `GET /api/ready`

**Behaviour.** Read the deployment’s named readiness checks. A failed check can make new work unavailable.

**Arguments.**

No path or query parameters, or request body.

**Return values.** HTTP 200 when ready or 503 when unavailable. JSON includes `ready` (boolean) and `checks` (array of named checks with `ok` and `detail`).

#### `GET /api/system/status`

**Behaviour.** Read public deployment and feature settings to decide which Composer, tutorial and secret-management controls to display.

**Arguments.**

No path or query parameters, or request body.

**Return values.** HTTP 200 · JSON object. Use the fields below to select controls and describe the deployment.

| Client use | Response fields |
| --- | --- |
| Show Composer availability and explain configuration problems | `composer_available`, `composer_reason`, `composer_missing_keys`, `plugin_policy_readiness` |
| Identify the authoring models and their settings | `composer_model`, `composer_advisor_model`, `composer_provider`, `composer_timeout_seconds`, `composer_tool_contract` |
| Show tutorial and secret-management controls | `tutorial_ready`, `tutorial_reason`, `user_secrets_enabled` |
| Display build and classification information | `frontend_build`, `classification_banner` |
| Identify the deployment for support | `instance_id`, `deployment_target`, `deployment_revision`, `deployment_replica` |

#### `GET /openapi.json`

**Behaviour.** Discover the deployed API version and its HTTP request and response schemas.

**Arguments.**

No arguments or request body.

**Return values.** HTTP 200 JSON OpenAPI document. Read `info.version`, `paths` and `components.schemas`.

#### `GET /metrics`

**Behaviour.** Scrape aggregate deployment metrics for an operator monitoring service.

**Arguments.**

Header — `Authorization` with the dedicated operator scrape bearer. No query parameters or body.

**Return values.** HTTP 200 Prometheus exposition text. HTTP 404 when unconfigured, 401 for an invalid or missing scrape credential when configured, or 503 if collection fails.

#### `WS /ws/runs/{run_id}`

**Behaviour.** Connect over WSS with a one-use ticket minted for this run. Reconnect with a new ticket and the last processed event sequence.

**Arguments.**

| Location | Argument | Type and constraints |
| --- | --- | --- |
| Path | `run_id` | string |
| Query | `ticket` | required opaque string |
| Query | `after_sequence` | integer, default 0 |

**Return values.** After the upgrade, JSON frames carry `run_id`, `timestamp`, `event_type`, `data` and an optional `event_sequence`. Progress and row errors are nonterminal. Completed, failed and cancelled events settle the run. See the troubleshooting section for close codes.

## Shared response models

Each table lists the fields of one JSON object. The individual call specifies whether the response contains a single object, an array or a nullable result.

### `ApprovalView`

| Response field | Type or allowed values |
| --- | --- |
| `approval_id` | string |
| `session_id` | string |
| `state_id` | string |
| `binding` | map to string |
| `requested_by_identity_id` | string |
| `approver_identity_id` | string |
| `requested_at` | timestamp |
| `decided_at` | timestamp or null |
| `decision` | `approved` / `rejected` / `revoked` / `superseded` or null |
| `request_note` | string or null |
| `decision_seen_at` | timestamp or null |
| `decided_by_identity_id` | string or null |
| `decision_note` | string or null |
| `revoked_by_identity_id` | string or null |
| `revocation_actor_kind` | string or null |
| `revocation_event_id` | string or null |

### `BlobMetadataResponse`

| Response field | Type or allowed values |
| --- | --- |
| `id` | string |
| `session_id` | string |
| `filename` | string |
| `mime_type` | `text/csv` / `text/plain` / `application/json` / `application/x-jsonlines` / `application/jsonl` / `text/jsonl` / `image/jpeg` / `image/png` / `application/pdf` |
| `size_bytes` | integer |
| `content_hash` | string or null |
| `created_at` | timestamp |
| `created_by` | `user` / `assistant` / `pipeline` |
| `source_description` | string or null |
| `status` | `ready` / `pending` / `error` |
| `creation_modality` | `verbatim` / `llm_generated` / `disambiguated` / `llm_generated_then_amended` |
| `created_from_message_id` | string or null |
| `creating_model_identifier` | string or null |
| `creating_model_version` | string or null |
| `creating_provider` | string or null |
| `creating_composer_skill_hash` | string or null |
| `creating_arguments_hash` | string or null |

### `ComposerOperationAcceptedResponse`

| Response field | Type or allowed values |
| --- | --- |
| `operation_id` | string |
| `kind` | `compose_message` / `compose_recompose` |
| `status` | `queued` / `running` / `completed` / `failed` |
| `poll_after_ms` | integer |

### `ComposerOperationStatusResponse`

| Response field | Type or allowed values |
| --- | --- |
| `operation_id` | string |
| `kind` | `compose_message` / `compose_recompose` |
| `status` | `queued` / `running` / `completed` / `failed` |
| `poll_after_ms` | integer |
| `cancel_requested` | boolean |
| `deadline_at` | timestamp |
| `deadline_remaining_ms` | integer |
| `result` | `MessageWithStateResponse` or null |
| `error` | `ComposerOperationError` or null |

### `ComposerPreferences`

| Response field | Type or allowed values |
| --- | --- |
| `freeform_intro_dismissed_at` | timestamp or null |
| `tutorial_completed_at` | timestamp or null |
| `tutorial_stage` | `build` / `run` / `audit` / `graduation` or null |
| `tutorial_session_id` | string or null |
| `tutorial_run_id` | string or null |
| `tutorial_source_data_hash` | string or null |
| `show_advanced` | boolean |
| `updated_at` | timestamp or null |

### `ComposerPreferencesResponse`

| Response field | Type or allowed values |
| --- | --- |
| `session_id` | string |
| `trust_mode` | `explicit_approve` / `auto_commit` |
| `density_default` | `high` / `medium` / `low` |
| `interpretation_review_disabled` | boolean |
| `updated_at` | timestamp |

### `ComposerProgressSnapshot`

| Response field | Type or allowed values |
| --- | --- |
| `phase` | `idle` / `starting` / `calling_model` / `using_tools` / `validating` / `saving` / `complete` / `failed` / `cancelled` |
| `headline` | string |
| `evidence` | array of string |
| `likely_next` | string or null |
| `reason` | `convergence_composition_budget` / `convergence_discovery_budget` / `convergence_wall_clock_timeout` / `tool_call_cap_exceeded` / `context_budget_exceeded` / `context_reduced` / `provider_auth_failed` / `provider_unavailable` / `plugin_crash` / `runtime_preflight_failed` / `planner_repair_exhausted` / `service_setup_failed` / `admission_refused` / `accounting_unavailable` / `client_cancelled` / `composer_idle` / `composer_complete` or null |
| `session_id` | string |
| `request_id` | string or null |
| `operation_id` | string or null |
| `session_operation_id` | string or null |
| `session_operation_epoch` | integer or null |
| `request_token` | string or null |
| `updated_at` | timestamp |
| `inflight_requests` | integer |

### `CompositionProposalResponse`

| Response field | Type or allowed values |
| --- | --- |
| `id` | string |
| `session_id` | string |
| `tool_call_id` | string |
| `tool_name` | string |
| `status` | `pending` / `committed` / `rejected` |
| `summary` | string |
| `rationale` | string |
| `affects` | array of string |
| `arguments_redacted_json` | `CompositionObject` |
| `base_state_id` | string or null |
| `committed_state_id` | string or null |
| `audit_event_id` | string or null |
| `pipeline_metadata` | `PipelineProposalMetadataResponse` or null |
| `created_at` | timestamp |
| `updated_at` | timestamp |

### `CompositionStateResponse`

| Response field | Type or allowed values |
| --- | --- |
| `id` | string |
| `session_id` | string |
| `version` | integer |
| `sources` | map to `CompositionObject` or null |
| `nodes` | `CompositionObjectList` or null |
| `edges` | `CompositionObjectList` or null |
| `outputs` | `CompositionObjectList` or null |
| `metadata` | `CompositionObject` or null |
| `is_valid` | boolean |
| `validation_errors` | array of `CompositionValidationErrorResponse` or null |
| `validation_warnings` | array of `ValidationEntryResponse` or null |
| `validation_suggestions` | array of `ValidationEntryResponse` or null |
| `derived_from_state_id` | string or null |
| `created_at` | timestamp |
| `composer_meta` | `CompositionObject` or null |
| `plugin_policy_findings` | array of `PluginPolicyFindingResponse` |

### `IdentityQuotaView`

| Response field | Type or allowed values |
| --- | --- |
| `identity_id` | string |
| `tokens_per_day` | string or null |
| `storage_bytes` | string or null |
| `container_tokens_per_day` | string or null |
| `container_storage_bytes` | string or null |
| `tokens_used_today` | string or null |
| `storage_bytes_used` | string |
| `policy_state` | `active` / `never_issued` / `suspended` |
| `can_edit` | boolean |
| `container_tokens_used_today` | string or null |
| `container_storage_bytes_used` | string |

### `LibraryEntryView`

| Response field | Type or allowed values |
| --- | --- |
| `entry_id` | string |
| `published_from_session_id` | string or null |
| `payload_digest` | string |
| `compartment_id` | string |
| `title` | string |
| `version` | integer |
| `published_by_identity_id` | string |
| `curated_by_identity_id` | string or null |
| `published_at` | timestamp |
| `accepted_at` | timestamp or null |
| `rejected_at` | timestamp or null |
| `rejection_note` | string or null |
| `deprecated_at` | timestamp or null |
| `recalled_at` | timestamp or null |
| `note` | string or null |
| `state` | `pending` / `accepted` / `rejected` / `deprecated` / `recalled` |

### `PluginSummary`

| Response field | Type or allowed values |
| --- | --- |
| `name` | string |
| `description` | string |
| `plugin_type` | `source` / `transform` / `sink` |
| `config_fields` | array of `ConfigFieldSummary` |
| `usage_when_to_use` | string or null |
| `usage_when_not_to_use` | string or null |
| `example_use` | string or null |
| `capability_tags` | array of string |
| `aggregation_output_modes` | array of `transform` / `passthrough` |
| `web_config_authority` | `user_configurable` / `user_configurable_with_policy` / `operator_profiled` |
| `policy_capabilities` | array of `CapabilityDeclaration` |
| `audit_characteristics` | `DerivedAuditCharacteristics` |
| `composer_hints` | array of string |
| `secret_requirements` | array of `PluginSecretRequirement` |

### `RelationshipView`

| Response field | Type or allowed values |
| --- | --- |
| `relationship_id` | string |
| `from_identity_id` | string |
| `to_identity_id` | string |
| `relationship_type` | `approver` |
| `asserted_by_identity_id` | string |
| `asserted_at` | timestamp |
| `effective_from` | timestamp or null |
| `effective_until` | timestamp or null |
| `note` | string or null |
| `revoked_at` | timestamp or null |
| `revoked_by_identity_id` | string or null |

### `ReviewRequestView`

| Response field | Type or allowed values |
| --- | --- |
| `request_id` | string |
| `session_id` | string |
| `state_id` | string |
| `requested_by_identity_id` | string |
| `reviewer_identity_id` | string or null |
| `requested_at` | timestamp |
| `cancelled_at` | timestamp or null |
| `request_note` | string or null |
| `open` | boolean |

### `RoleView`

| Response field | Type or allowed values |
| --- | --- |
| `role_id` | string |
| `identity_id` | string |
| `role` | `admin` / `approver` / `reviewer` / `user` / `curator` / `auditor` / `oversight` |
| `scope` | string or null |
| `expires_at` | timestamp or null |
| `note` | string or null |
| `granted_by_identity_id` | string or null |
| `granted_at` | timestamp |
| `revoked_at` | timestamp or null |

### `SessionResponse`

| Response field | Type or allowed values |
| --- | --- |
| `id` | string |
| `user_id` | string |
| `title` | string |
| `created_at` | timestamp |
| `updated_at` | timestamp |
| `archived` | boolean |
| `forked_from_session_id` | string or null |
| `forked_from_message_id` | string or null |
