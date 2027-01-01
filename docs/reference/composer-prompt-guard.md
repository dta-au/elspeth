# Composer prompt guard

Version 0.8.22 uses Azure AI Content Safety Prompt Shields in front of Composer
and advisor model requests. Detection belongs to Azure; ELSPETH sends the
supported input, enforces its result and records a sanitized authoring audit.
Graph validation, independent advisor review, credential redaction and operator
approvals still apply.

## Operator configuration

Configure each role independently with an HTTPS Content Safety resource origin
and a dedicated subscription key. These settings are read once at Web startup.
Neither role inherits the other role's guard or any model-provider credential.

| Environment variable | Value |
| --- | --- |
| `ELSPETH_WEB__COMPOSER_PROMPT_GUARD` | JSON object for primary Composer requests |
| `ELSPETH_WEB__COMPOSER_ADVISOR_PROMPT_GUARD` | Independent JSON object for advisor requests |
| `ELSPETH_WEB__COMPOSER_PROMPT_GUARD_MODE` | `required` by default; explicit `debug-when-unconfigured` for development |

Each guard object has exactly these fields:

| Field | Meaning |
| --- | --- |
| `adapter` | `azure_prompt_shields`; may be omitted because it is the only 0.8.22 adapter |
| `endpoint` | HTTPS resource origin, such as `https://example-resource.cognitiveservices.azure.com`; no path, userinfo, query or fragment |
| `subscription_key` | Required subscription credential, injected from the deployment's secret store |
| `timeout_seconds` | Positive number, at most 60 seconds; defaults to 10 seconds. One deadline covers every Azure batch and any eligible retry in the check |

For example, the object shape is:

```json
{
  "adapter": "azure_prompt_shields",
  "endpoint": "https://example-resource.cognitiveservices.azure.com",
  "subscription_key": "replace-from-secret-store",
  "timeout_seconds": 10.0
}
```

Supply each JSON object through the deployment's existing secret injection
mechanism. Do not commit a populated object or put the credential in pipeline
options. A literal JSON `null` clears that role's mount. The application may
load with an unconfigured mount, but protected authoring is refused in the
default `required` mode. Operators upgrading existing installations must
configure both mounts before using protected authoring.

`debug-when-unconfigured` explicitly permits a missing mount and records
`debug_bypass`. That state is unprotected. It never bypasses a configured
guard's block, timeout, service failure or invalid response. This is a separate
Web configuration key; signing/linter modes and raw-secret development flags
do not control it.

## Input and failure behavior

The adapter uses the
[standalone Prompt Shields 2024-09-01 API](https://learn.microsoft.com/en-us/rest/api/contentsafety/text-operations/shield-prompt?view=rest-contentsafety-2024-09-01).
Genuine latest-user text goes into `userPrompt`; untrusted graph and tool text
goes into `documents`. Trusted deployment instructions and exact registered
catalog references remain outside attack classification. User, graph, model
and tool argument values remain untrusted. Credentials are screened before
guard egress.

Azure accepts a prompt of at most 10,000 characters and at most five documents
totaling 10,000 characters per call. Owned producers retain complete semantic
units of structured context and decoded tool arguments. Their concatenation
must exactly match the original provider text; the metadata never reaches the
model provider. ELSPETH packs complete units and history messages into bounded
documents, requires every batch to pass, and never cuts a string value or
truncates history to fit. Each packed document and the user prompt must each be
at most 10,000 characters; ELSPETH sets no limit on how many packed documents one
check may contain, so the number of Azure calls grows with the untrusted input
(the credential screen before egress keeps its own size limits). A chat message
has at most 10,000 characters in every mode, with or without a guard; a longer
one is refused with HTTP 422 before it is stored. The guard's limit counts the
characters of a message as its author wrote them, in its own turn and as history
in later turns. Where a guard is mounted or the mode is `required`, any other
text that is checked as one unit is refused over 10,000 characters too. With
no guard mounted in `debug-when-unconfigured` mode, that size limit does not
apply. Unsupported image, audio or file input and invalid Unicode are refused in
every mode. These are explicit coverage limits, not clean verdicts. See
[Azure input limits](https://learn.microsoft.com/en-us/azure/ai-services/content-safety/region-availability).

Each call carrying new document units or the selected recent window also carries
the check prompt. A prompt-only call is sent when the request has no new units
and no window, and its exact prompt has not been allowed. A check is sent only when its
planned calls carry every document exactly once and every call carries the
check prompt; any other plan is refused as unsupported input and admits
nothing. Larger inputs require more sequential Azure batches. One deadline
covers every batch and eligible retry;
it defaults to 10 seconds and permits at most 60 seconds. A blocked call stops
later batches. Request preparation and required audit settlement are outside
that interval. All batches must pass within it; a large supported input can
time out and refuse dispatch.
Inspection can incur Azure work even if later model admission refuses. Both
configured and unconfigured policy fingerprints bind the numerical input limits.
Historical audits retain their original policy and request hashes.

### Reuse of earlier allows within a session

Each new document unit is sent with the prompt of the check in which it enters.
A unit is a message's remaining evidence, a content part, a tool argument part
or a provider thinking part. Already allowed units in the current request form a
window of up to 10,000 characters, selected from the end as whole units and sent
in request order with the current prompt. A window call is reused only when its
prompt and inspected text digests match an allowed call. A check with no new
units and no window sends the prompt alone unless that exact prompt is allowed.

Reuse is scoped to session, policy fingerprint, mode and role. Entries contain
digests only, expire 24 hours after admission and can leave the bounded process
cache sooner. A completed allow is admitted after its audit settles. Completed
allows from a check ending in timeout, service error or cancellation can also be
admitted after audit. A call that is blocked or returns an invalid response
decides the check: its audit records that decision and the check admits nothing,
even when closing the request then fails or the check deadline passes. The
stored record names the call result that ended the check, even if closing the
connection then failed. A cancellation that arrives while the request closes
cancels the caller, and the audit records the completed decision. A failed
audit write admits nothing. The complete request passes local validation.

Version 2 audit records contain `units_scanned` and `units_reused`. Version 3
records keep those fields and add `calls_planned`, `calls_sent`, `calls_reused`,
`calls_retried`, `window_units` and `window_characters`. ELSPETH does not
rewrite stored audit records, and nothing in ELSPETH interprets their version.
A version 2 record has `units_scanned` and `units_reused` and none of the call
or window counts. In version 3, `units_scanned` counts the new document units in
the calls the check started; `units_reused` counts the request's document units
already allowed for this session, policy, mode and role, including those sent
again in the window; the user prompt is not counted as a unit. `window_units`
and `window_characters` count the window text the check sent, and are zero when
the window call was reused. `calls_planned` counts the calls the check planned,
`calls_sent` the planned calls it started, `calls_reused` the planned calls
skipped because the prompt, and for a window call the same inspected text in
the same order, were already allowed, and `calls_retried` the retries of
started calls. `calls_sent + calls_reused` is at most `calls_planned`, and
equal to it when every planned call ran or was reused. A call that stops the
check, or a transport that fails to open, leaves the remaining planned calls
unsent. No audit field contains inspected text.

A detected attack blocks the protected model request. A missing/malformed
verdict, document-analysis count mismatch, HTTP/network error, timeout or
response exceeding 65,536 bytes makes the guard unavailable and also refuses
dispatch. A transport error, HTTP 429 or HTTP 5xx permits one retry inside the
check deadline. The client does not follow redirects, rewrite content or fall
back to a local detector. A separate authoring audit records the decision;
raw input, provider error bodies and credentials are excluded from that audit.

The historical advisor regex prescan no longer produces decisions. Existing
prescan audit records remain readable. A service block preserves existing
graph state; it does not undo valid work committed earlier in the request.
When a new session needs a generated title, its protected title call finishes
before primary composition and consumes the same admitted operation deadline.
A title guard refusal stops that turn before primary work begins.

Sessionless startup model probes skip paid verification because they have no
durable authoring lifecycle for the guard audit. The standalone AWS ECS
`verify-bedrock` model probe also refuses with
`bedrock_prompt_guard_audit_unavailable` until it has that custody. Neither
probe qualifies model access, and the debug mode does not grant an audit
exemption. Separate runtime Bedrock guardrail checks keep their Landscape
audit lifecycle.

## Support boundary

0.8.22 implements Azure text checking with subscription-key authentication.
Bedrock and GCP adapters and open integrations remain reserved and are not
configurable in release 0.8.22. Runtime graph prompt-shield/content-safety
transforms are configured separately and are not executed by this authoring
mount.

An API version identifies the Azure protocol, not immutable detector model
bytes. Offline contract tests verify integration and refusal behavior; they
do not establish detector accuracy, false-positive rates or deployment health.
Qualify the configured resource separately with benign and attack controls
before relying on its protection.
