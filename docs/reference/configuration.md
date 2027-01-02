# Configuration Reference

Complete reference for ELSPETH pipeline configuration.

---

## Table of Contents

- [Configuration File Format](#configuration-file-format)
- [Top-Level Settings](#top-level-settings)
- [Web Plugin Policy](#web-plugin-policy)
- [Identity and Single Sign-On](#identity-and-single-sign-on)
- [Secrets Settings](#secrets-settings)
- [Source Settings](#source-settings)
- [Queue Settings](#queue-settings)
- [Sink Settings](#sink-settings)
- [Transform Settings](#transform-settings)
  - [LLM transform (`llm`)](#llm-transform-llm)
- [Gate Settings](#gate-settings)
- [Aggregation Settings](#aggregation-settings)
- [Coalesce Settings](#coalesce-settings)
- [Pipeline Dependencies](#pipeline-dependencies)
- [Commencement Gates](#commencement-gates)
- [Collection Probes](#collection-probes)
- [Landscape Settings (Audit Trail)](#landscape-settings-audit-trail)
- [Concurrency Settings](#concurrency-settings)
- [Rate Limit Settings](#rate-limit-settings)
- [Telemetry Settings](#telemetry-settings)
- [Checkpoint Settings](#checkpoint-settings)
- [Retry Settings](#retry-settings)
- [Payload Store Settings](#payload-store-settings)
- [Environment Variables](#environment-variables)
- [Expression Syntax](#expression-syntax)
- [Complete Example](#complete-example)

---

## Configuration File Format

ELSPETH uses YAML configuration files with environment variable expansion:

```yaml
# Standard variable expansion
landscape:
  url: ${DATABASE_URL}

```

```yaml
# With default value
landscape:
  url: ${DATABASE_URL:-sqlite:///./audit.db}
```

Configuration is loaded with this precedence (highest first):
1. Environment variables (`ELSPETH_*`)
2. Config file (settings.yaml)
3. Pydantic schema defaults

Nested environment variables use double underscore: `ELSPETH_LANDSCAPE__URL`.

---

## Top-Level Settings

| Field | Type | Required | Default | Description |
|-------|------|----------|---------|-------------|
| `sources` | object | **Yes** | - | Named source plugin configurations (one or more per run; map of source name → source config) |
| `sinks` | object | **Yes** | - | Named sink configurations (at least one required) |
| `queues` | object | No | `{}` | Named pass-through queue nodes for explicit fan-in (required when multiple producers feed one processing node) |
| `llm_profiles` | object | No | `{}` | Operator-owned LLM provider profiles keyed by opaque alias; an `llm` transform can select a profile instead of carrying raw provider config |
| `default_llm_profile` | string | No | - | Preferred profile alias; must name a configured `llm_profiles` entry |
| `run_mode` | string | No | `"live"` | Execution mode: `live`, `replay`, `verify` |
| `replay_from` | string | No | - | Run ID to replay/verify against (required for replay/verify modes) |
| `transforms` | list | No | `[]` | Ordered transforms to apply |
| `gates` | list | No | `[]` | Config-driven routing gates |
| `coalesce` | list | No | `[]` | Fork path merge configurations |
| `row_unions` | list | No | `[]` | `row_union` barriers — wait for every declared fork branch of a row, then release those branch tokens as one indivisible group in declared branch order. Payloads pass through untouched; unlike `coalesce` it merges no fields |
| `collectors` | list | No | `[]` | Collectors — the closer of an expand group. Buffers every member of one group and flushes on end of group only, using the same batch-transform plugin contract as `aggregations` |
| `scopes` | list | No | `[]` | Scope bindings pairing a multi-row transform opener with its collector closer; `policy` is required with no default |
| `max_bound_region_depth` | int | No | `5` | Maximum supported bound-region nesting depth; the builder rejects deeper nesting. The ceiling is 64 |
| `max_expand_group_width` | int | No | `100000` | Maximum members one expansion may mint; the engine refuses a wider expansion at the opener and routes the row through the transform error channel. The ceiling is 10000000 |
| `aggregations` | list | No | `[]` | Batch processing configurations |
| `depends_on` | list | No | `[]` | Pipeline dependencies — run these before the main pipeline |
| `commencement_gates` | list | No | `[]` | Go/no-go conditions evaluated after dependencies complete |
| `collection_probes` | list | No | `[]` | Must be empty or absent since 0.8.18; see [Collection Probes](#collection-probes) |
| `landscape` | object | No | (defaults) | Audit trail configuration |
| `concurrency` | object | No | (defaults) | Parallel processing settings |
| `retry` | object | No | (defaults) | Retry behavior settings |
| `payload_store` | object | No | (defaults) | Large blob storage settings |
| `checkpoint` | object | No | (defaults) | Crash recovery settings |
| `rate_limit` | object | No | (defaults) | External call rate limiting |
| `telemetry` | object | No | (defaults) | Telemetry export configuration |
| `secrets` | object | No | (defaults) | Secret loading configuration |

### Run Modes

| Mode | Behavior |
|------|----------|
| `live` | Execute normally, make real external calls |
| `replay` | Reconstruct audited source rows and external responses from `replay_from`; execute the pipeline without contacting those providers or publishing configured sinks |
| `verify` | Read current sources and call providers, compare source rows, stable call response fields and deterministic step results with `replay_from`, and publish no configured sinks |

Replay and verify require a completed, compatible source run with retained
payloads and call evidence. The source run may have been interrupted and
resumed; only the attempts that decided a row are repeated. The runtime rejects
missing or ambiguous evidence, changed graph or plugin implementations, and
capabilities it cannot safely run in the selected mode. Both modes write a new
Landscape audit run. They require `replay_from` to be a string; quote an
all-digit run ID in YAML so the YAML parser does not turn it into an integer.
They compare canonical rows at each sink boundary, including node, role, ingest
sequence, disposition, and payload hash; this does not compare serialized sink
bytes or external artifacts. A mismatch makes verify fail with exit code 2 and
a `verification_mismatch` event. Replay and verify must run with
`concurrency.max_workers: 1`; the source live run may use a different worker
count, including the default of 4.

**Not yet met in 0.8.22.** Declare decimal columns as `float` in the source
schema before the live run so replay does not read `1.0` as `1` and stop
when a later step turns it into different text.

If you plan to replay or verify an LLM transform with two or more queries,
use `pool_size: 1` for the original live run and keep that setting for later
runs. Set it in the profile for a profile-bound transform. Ordered queries
already run sequentially. Concurrent queries can finish in a different
order on each run, so replay and verify refuse them before contacting the
provider. A live run with concurrent queries remains available for inspection.

Verification uses a fixed, non-configurable response comparison policy. It
ignores only these fields:

| Call evidence | Fields excluded from comparison |
|---------------|---------------------------------|
| LLM | `raw_response.id` and `raw_response.created` |
| HTTP and HTTP redirect | `Date` headers, matched case-insensitively in both `headers` and `transport.headers` |
| HTTP POST to a path ending in `/chat/completions`, with a parsed JSON body containing a `choices` array | In addition to `Date`: `body.id`, `body.created`, `body_size`, `transport.body_b64`, and case-insensitive `Content-Length` headers in both header representations |

All other response fields are compared, including `x-request-id`, `Set-Cookie`,
`cf-ray`, rate-limit headers, and `system_fingerprint`. Changes to these fields
produce a mismatch even when the returned content is unchanged. Generic HTTP
JSON responses retain `id`, `created`, body size, body bytes, and `Content-Length`
in the comparison. Both complete raw responses remain in the audit trail;
inspect them to distinguish metadata drift from content changes. The call
verification mismatch error also states this policy (in the `error` field of
the JSON `verification_mismatch` event).

Replay and verify retain `sink_write` operations as durable records of virtual
sink processing. The operation name does not imply external publication. Its
sink effect records `descriptor_mode: no_publication`,
`publication_performed: false`, and `publication_evidence_kind: virtual`.
The effect's member records retain the rows used for the sink-boundary
comparison. Any virtual artifact descriptor identifies audit evidence, not a
file written to the configured sink. Read the effect's publication fields
alongside the operation when determining whether a sink wrote externally.

Dependency runs, collection probes,
commencement gates, audit export, remote telemetry, and remote Key Vault
secrets are refused in these modes until they have an explicit replay or verify
contract.

---

## Web Plugin Policy

The web service compiles one operator-owned plugin policy at startup. Its
required authorization set is:

- sources: `source:csv`, `source:json`, `source:llm`, `source:text`
- transforms: `transform:batch_experiment_compare`, `transform:batch_replicate`,
  `transform:batch_stats`, `transform:field_mapper`, `transform:file_inject`,
  `transform:line_explode`, `transform:llm`, `transform:reference_join`,
  `transform:report_assemble`, `transform:web_scrape`
- sinks: `sink:csv`, `sink:document`, `sink:json`, `sink:text`

The operator-profiled LLM is request-available only when that principal has at
least one usable configured profile. Missing LLM or tutorial credentials do
not hide CSV/JSON/text authoring.

Authorize every optional web plugin with its kind-qualified ID in
`plugin_allowlist`. An installed plugin that is absent from this list remains
available to CLI and batch runs but is hidden from every web discovery,
authoring, import, validation, and execution surface.

The allowlist *authorizes*; it does not *guarantee availability*. For example,
the [AWS S3 source](#aws-s3-sink) also needs a usable operator profile.
The web allowlist has no effect on CLI or batch runs.

The required authorization set above is always authorized regardless of
`plugin_allowlist`; the allowlist only adds optional plugins on top of it,
and repeating a required ID is harmless. An empty or unset allowlist
therefore authorizes exactly the required core — it does not mean "allow
every installed plugin". Startup fails when an allowlisted plugin is not
installed.

The Composer's own chat and advisor models are configured separately from
the plugin policy (`ELSPETH_WEB__COMPOSER_MODEL`,
`ELSPETH_WEB__COMPOSER_ADVISOR_MODEL`). See
[Web LLM Configuration](environment-variables.md#web-llm-configuration) for
how every web LLM surface — Composer models, operator LLM profiles, the
tutorial profile, and the allowlist — fits together.

### Environment configuration

Collection and mapping values use JSON. This example enables the AWS Bedrock
prompt and output controls, requires both controls, and selects a keyless
Bedrock profile for the tutorial:

> **This is the plain-environment-file form** — systemd, Docker Compose, or any
> deployment where you set these variables yourself. It is **not** the AWS ECS
> form. There, the Terraform scenario module creates both Guardrails and renders
> their identifiers for you, so the hand-written `guardrail_identifier` and
> `guardrail_version` values below would name Guardrails nothing owns. Configure
> that deployment through the module's variables instead — see
> [Where each deployment sets these](environment-variables.md#where-each-deployment-sets-these).

```bash
ELSPETH_WEB__PLUGIN_ALLOWLIST='["transform:aws_bedrock_prompt_shield","transform:aws_bedrock_content_safety"]'
ELSPETH_WEB__PLUGIN_PREFERENCES='{"prompt_shield":["transform:aws_bedrock_prompt_shield"],"content_safety":["transform:aws_bedrock_content_safety"]}'
ELSPETH_WEB__PLUGIN_CONTROL_MODES='{"prompt_shield":"required","content_safety":"required"}'
ELSPETH_WEB__LLM_PROFILES='{"standard":{"provider":"bedrock","model":"bedrock/anthropic.claude-3-haiku-20240307-v1:0","region_name":"ap-southeast-2"}}'
ELSPETH_WEB__DEFAULT_LLM_PROFILE='standard'
ELSPETH_WEB__BEDROCK_GUARDRAIL_PROFILES='[{"alias":"prompt-default","plugin":"aws_bedrock_prompt_shield","guardrail_identifier":"operatorpromptguardrail","guardrail_version":"7","region":"ap-southeast-2"},{"alias":"content-default","plugin":"aws_bedrock_content_safety","guardrail_identifier":"operatorcontentguardrail","guardrail_version":"4","region":"ap-southeast-2"}]'
ELSPETH_WEB__BEDROCK_GUARDRAIL_DEFAULT_PROFILES='{"aws_bedrock_prompt_shield":"prompt-default","aws_bedrock_content_safety":"content-default"}'
```

AWS ECS acceptance treats those seven strings as one protected assignment.
The controller hashes their exact raw values, stores the binding in the bound
scenario inventory, and compares every returned candidate/verifier task
definition byte-for-byte with that inventory, together with the live Bedrock
model and AWS region. The Guardrail receipt and durable receipt store must
match the same protected binding; a substituted bundle with a recomputed hash
does not satisfy the contract.

Preference arrays are ordered. When a capability has multiple authorized
implementations, list every implementation exactly once in the desired order.
`required` mode blocks a pipeline unless the selected implementation is
available and covers every applicable path. `recommend` mode keeps the
control advisory.

An OpenRouter, Azure or gateway LLM profile must declare `credential_scope` and an
operator-owned `credential_ref`. A server-scoped profile resolves only through
the server store; a user-scoped profile resolves only through that principal's
store. Web-authored pipeline state stores the opaque profile alias, not the
provider, model, endpoint, or credential binding.
Model requests go to the configured provider address only.

An operator may set `pool_size` to an integer of at least 1 in an `llm_profiles`
entry. It bounds concurrent provider calls within each profile-bound LLM
transform; omitting it leaves the transform's sequential default. The profile
setting does not apply to LLM sources or transforms with
`query_input_mode: ordered`, which always run sequentially. In batch YAML, a
pooled profile requires a literal `query_input_mode` of `upstream` or `ordered`
when that option is present; an environment placeholder is refused before
expansion. Authors and the Composer cannot set `pool_size` or
`max_capacity_retry_seconds` on a profile-bound LLM transform. Both sequential
and pooled queries use the same one-hour default for a busy or unavailable service.

For profiled LLM sources and transforms, `temperature` belongs to the
operator's LLM profile. An omitted profile setting adds no temperature option;
an explicit number from `0.0` to `2.0` is forwarded, and explicit `null` omits
the parameter from the provider request. Authored profiled nodes cannot set or
override it, including with `null`. Unprofiled YAML nodes can still configure
temperature directly. Use explicit sampling only for a deployment that
supports it; deployment aliases do not identify model capabilities.

**Omission and zero are different.** Leaving temperature out of a profile
omits it from completion and runtime-preflight requests on every provider,
as does `temperature: null` (JSON profiles use `"temperature": null`).
An explicit number, including zero, is sent
unchanged in both paths; a provider rejection is a configuration error, not
a reason to retry with a different sampling setting.

**Check the exact provider, model and reasoning mode.** Zero is not a
universal reasoning-model setting and does not guarantee identical outputs.
Some deployments require omission; [Claude thinking](https://platform.claude.com/docs/en/claude_api_primer)
requires temperature 1 or unset, and [Bedrock Claude Opus 4.7](https://docs.aws.amazon.com/bedrock/latest/userguide/model-card-anthropic-claude-opus-4-7.html)
recommends omitting sampling parameters. [OpenAI GPT-5.1/5.2](https://developers.openai.com/api/docs/guides/latest-model?model=gpt-5.2)
supports temperature only with provider reasoning effort `none`.
[Azure's reasoning-model guide](https://learn.microsoft.com/en-us/azure/foundry/openai/how-to/reasoning)
lists deployment-specific restrictions. For OpenRouter, check the underlying
model/provider: its [generic parameter range](https://openrouter.ai/docs/api_reference/parameters)
does not guarantee support on every route. Normal completion and preflight
preserve your configured intent; successful readiness alone does not prove
that an intermediary applied every sampling parameter.

`ELSPETH_WEB__DEFAULT_LLM_PROFILE` must name a configured profile or the
service refuses to start — so renaming or removing a profile this still points
at will break a previously healthy deployment on its next restart; change both
together. The tutorial needs *a* profile, not a dedicated one: point it at an
ordinary general-purpose alias rather than inventing a `tutorial` alias, which
would otherwise appear in every unrelated pipeline's audit trail. It is also the
alias listed first for authors and used by the Composer's worked examples, so it
should name a general-purpose tier. Setting it enables the first-run tutorial, whose
launch contract needs more than the profile alone: the tutorial pipeline is
exactly one `csv`/`json` source, the `web_scrape`, `llm`, and `field_mapper`
transforms, and one `json` sink, and every one of those plugins must be
installed and available (with required-control coverage satisfied when
prompt-shield/content-safety modes are `required`). The three tutorial
transforms are part of the required core, but keep them listed explicitly in
deployment allowlist templates so the tutorial's dependency set stays
visible, and verify the tutorial rows in `GET /api/system/status` after any
policy change. See
[Web LLM Configuration](environment-variables.md#web-llm-configuration).

Bedrock Guardrail profiles follow the same separation. Web authors select only
an opaque `profile`, row `fields`, `schema`, and, for content safety, `source`.
The operator-owned Guardrail identifier, immutable numeric version, and region
are lowered only for validation and execution. When a plugin has multiple
profiles, configure its choice explicitly in
`ELSPETH_WEB__BEDROCK_GUARDRAIL_DEFAULT_PROFILES`; plugin preferences select the
implementation, while this mapping selects that implementation's private
binding. Credentials come from the AWS default SDK chain. On ECS, grant the
required Bedrock permissions to the task role; never place access keys or
custom endpoints in profile or pipeline configuration.

### Startup, restart, and remediation

Restart the web service after changing the allowlist, preferences, control
modes, profile definitions, or tutorial profile. The process policy is frozen
after startup; secret availability is recomputed per principal and again before
execution.

Startup fails with a sanitized configuration error when the core is missing,
an ID is malformed or duplicated, an authorized plugin is not installed or
locally usable, a required capability has no implementation, a preference
order is incomplete, or an authorized plugin lacks canonical version/hash
identity. Correct the named setting or plugin ID and restart; the error does
not echo raw JSON or private profile bindings.

Saved states that reference a now-disabled plugin remain readable and
exportable in their authored form. Remove or replace each component using the
web repair action before validation or execution. The server does not fetch a
hidden plugin schema and does not silently re-enable the component.

### Readiness and audit evidence

`GET /api/system/status` exposes separate sanitized rows for policy
compilation, required core, local capability configuration, live provider
health, tutorial profile configuration, and tutorial required-control
coverage. A missing tutorial profile disables the tutorial without hiding
ordinary CSV/JSON/text authoring. The authenticated launch path rechecks the
principal's profile credential and the complete tutorial candidate immediately
before creating a run; a failed check returns a typed HTTP 409.

Every web run records the policy hash, principal snapshot hash, authorized and
available IDs, selected implementations, safe profile aliases, plugin code
identities, and closed decision codes introduced in Landscape epoch 23 and
retained in epoch 25. Readiness,
errors, logs, telemetry, persisted state, and exports omit private profile
bindings.

Every validation or execution request receives a principal-scoped availability
snapshot. Execution freezes one fresh snapshot before creating the run, and
the same snapshot controls initial plugin construction and delayed export-sink
construction. A saved pipeline whose plugin has since been disabled is rejected
before a run or plugin instance is created.

Operator-profiled web plugins expose only an opaque `profile` alias plus safe
pipeline options. Provider, model, endpoint, and credential bindings are
lowered in memory for execution; Landscape run/node configuration and exported
audit data retain the authored alias form. CLI and batch configuration remain
explicit and unrestricted by web policy: `instantiate_plugins_from_config()`
and `make_sink_factory()` consume normal pipeline settings without `WebSettings`
or a web availability snapshot.

---

## Identity and Single Sign-On

The web service authenticates browsers against either its own local user store
or exactly one external identity provider. `auth_provider` selects which, and
every other setting in this section is that choice's configuration for this
container. The build carries no credentials and the profile carries no
deployment facts, so registering a client with an identity provider is a
deployment-time action taken by whoever runs ELSPETH, against their own tenant
or user pool. Moving a container from one provider to another is a
configuration change and a restart, never a rebuild.

The backend is a **confidential client**: it redeems the authorization code
server-side. The browser never holds `sso_client_secret` and never performs the
token exchange, so the implicit flow must not be enabled on the client you
register.

These are web-service settings, set as `ELSPETH_WEB__*` environment variables
(`ELSPETH_WEB__AUTH_PROVIDER`, `ELSPETH_WEB__SSO_CLIENT_ID`, and so on), not in
the pipeline `settings.yaml`. Collection values are JSON arrays, as elsewhere in
[Environment configuration](#environment-configuration). An unrecognized
`ELSPETH_WEB__` name is refused at startup rather than ignored, so a deployment
still exporting a setting that has since been removed — the retired `oidc_*`
browser-client settings, for instance — does not boot.

[Identity Providers](../guides/identity-providers.md) walks through registering
a client with each provider and pointing a container at it. This section is the
per-setting reference.

### A partial identity configuration does not start

Every rule below is enforced when `WebSettings` is constructed, which happens
before the application is assembled. A deployment that omits a required setting,
or carries one belonging to a different provider, raises a configuration error
and the process exits.

This is not a degraded mode. There is no container to probe, no
`/api/system/status` to read, and nothing for
[readiness](#readiness-and-audit-evidence) to report, because readiness never
runs. An orchestrator sees a task that fails to start, not an unhealthy task.
Read the startup error, not the health check.

### Providers

`auth_provider` names one profile. Each profile declares what it additionally
requires, what it additionally accepts, and — by subtraction — what it refuses.

| `auth_provider` | Identity source | Additionally required | Additionally optional | Refused |
|-----------------|-----------------|-----------------------|-----------------------|---------|
| `local` | ELSPETH's own user store; no external provider | - | - | `entra_tenant_id` |
| `entra` | Microsoft Entra ID; issuer derived from the tenant | `entra_tenant_id` | - | `google_hosted_domain`, `sso_endpoint_origins`, `sso_issuer` |
| `google` | Google Workspace; issuer fixed at `https://accounts.google.com` | `google_hosted_domain` | - | `entra_tenant_id`, `sso_endpoint_origins`, `sso_issuer` |
| `oidc` | Generic OIDC provider, including AWS Cognito | `sso_issuer` | `sso_endpoint_origins` | `entra_tenant_id`, `google_hosted_domain` |
| `vanguard` | VANguard; issuer supplied by the operator | `sso_issuer` | - | `entra_tenant_id`, `google_hosted_domain`, `sso_endpoint_origins` |

Any value outside this list is rejected by the schema before any of these rules
run: `auth_provider: Input should be 'local', 'oidc', 'entra', 'vanguard' or
'google'`.

Three properties of this table are worth stating explicitly, because each one
surprises operators:

**Required means required for the provider you selected.** Every non-`local`
provider also requires the common confidential-client set — `sso_client_id`,
`sso_client_secret`, `sso_transaction_secret`, `public_base_url`,
`compartment_id`, `quota_default_tokens_per_day` and
`quota_default_storage_bytes` — on top of the profile-specific column above. A
missing member of either set is named individually:

```
auth_provider='oidc' requires: sso_issuer
```

**A setting belonging to another provider is refused by name, not ignored.**
Configuring `entra_tenant_id` under `oidc` is a startup failure, not a
harmlessly unused variable:

```
auth_provider='oidc' does not use: entra_tenant_id, google_hosted_domain
(configuring a setting for a different IdP is silently ignored otherwise)
```

The refused column is *derived* — each profile subtracts the settings it uses
from the set of all provider-specific settings — so it cannot drift out of step
with the profiles the way a hand-maintained list would. This is also why
`sso_endpoint_origins` is refused everywhere except `oidc`: only the generic
profile declares it.

**Under `auth_provider=local` the refusal is narrow.** Only `entra_tenant_id`
is checked (`Local auth does not use entra_tenant_id`). A leftover
`ELSPETH_WEB__SSO_CLIENT_ID` or `ELSPETH_WEB__SSO_ISSUER` in a local deployment
is accepted and does nothing. Do not read a clean local startup as evidence
that an SSO configuration is correct — it is only evidence that it was never
consulted.

### Provider selection and local authentication

| Field | Type | Required | Default | Description |
|-------|------|----------|---------|-------------|
| `auth_provider` | string | No | `"local"` | `local`, `entra`, `google`, `oidc`, or `vanguard`. Selects the profile that decides every other rule in this section |
| `registration_mode` | string | No | `"open"` | `open`, `email_verified`, or `closed`. Governs **local** self-registration only. Under any identity provider it is accepted and inert: an SSO first login is always pending an administrator regardless of this value |
| `workflow_governance` | string | No | `"off"` | `off` or `on`. See [run approval and readiness requirements](environment-variables.md#elspeth_web__workflow_governance). |
| `dev_admin_user` | string | `local` only | - | Allows one named local user to manage local accounts (`/api/auth/admin/users`). Active administrators retain access when unset. Setting it under any identity provider refuses at load: `dev_admin_user requires auth_provider=local; IdP deployments must not carry it`. A blank value is refused too |

`registration_mode: email_verified` on a non-local host (anything other than
`127.0.0.1`, `localhost` or `::1`) additionally requires a publicly reachable
`public_base_url`, so that verification links are never derived from a request
`Host` header. A verification link verifies the address and can be opened on any
device. The user then signs in with their password. The account waits for an
administrator from that first sign-in on.

### Confidential client (required by every identity provider)

| Field | Type | Required | Default | Description |
|-------|------|----------|---------|-------------|
| `sso_client_id` | string | Yes (every IdP) | - | The client identifier issued when you registered ELSPETH with your provider |
| `sso_client_secret` | secret | Yes (every IdP) | - | The client secret for that registration. Held server-side only; never sent to the browser. Supply by reference from a secret store, never as an environment literal |
| `sso_transaction_secret` | secret | Yes (every IdP) | - | Seals the login transaction cookie carrying the PKCE verifier, state, and nonce. Independent of `secret_key`, so rotating one does not invalidate the other. Generate with `openssl rand -base64 32` and place the value in a secret store; supply by reference, never as an environment literal |
| `public_base_url` | string | Yes (every IdP) | - | This deployment's externally visible origin. Must be a bare origin — scheme, host, and optional port, with no path, query, or fragment — and must be public HTTPS unless it is an HTTP loopback address for local development. A trailing slash is stripped |
| `compartment_id` | string | Yes (every IdP; also when workflow governance is on) | - | Operator-declared marking for this container's identities and artifacts. It must match `[a-z0-9][a-z0-9-]{0,62}`; readiness requires it when workflow governance is on because library rows and audit metadata carry the marking |
| `quota_default_tokens_per_day` | int | Yes (every IdP; also whenever any `quota_*` setting is configured) | - | Daily LLM token allowance written into each identity's quota policy row at activation. Must be greater than 0 |
| `quota_default_storage_bytes` | int | Yes (every IdP; also whenever any `quota_*` setting is configured) | - | Blob storage allowance written into the same row. Must be greater than 0 |

The two quota defaults are required rather than defaulted because an activated
identity spends the container's shared LLM credential: without a policy row
there is no ceiling to enforce. An administrator may override either number per
identity afterwards.

There is no separate switch for the quota system: configuring **any** of the four
`quota_*` settings turns it on, and the server then refuses to start unless
**both** per-identity defaults are set. A policy row stores a value for tokens
and for storage, and an administrator sets one at a time, so the value they do
not type for a person's first cap comes from these defaults. A local-auth
deployment with none of the four configured runs with quotas off: usage is
still shown in People & access, and no personal cap can be stored.

A blank value is never treated as a value. `sso_client_id`, `sso_issuer`,
`entra_tenant_id`, `google_hosted_domain`, `compartment_id` and the four
endpoint overrides are rejected outright with `must not be blank (omit the
field or set to a non-empty value)`. A blank secret is reported as the missing
required setting it is, and a blank `public_base_url` as `public_base_url must
not be empty`. This matters more than it
looks: an empty environment variable in a task definition
(`ELSPETH_WEB__SSO_ISSUER=`) would otherwise satisfy every "is it set?" check
on the way to a deployment that cannot complete a login.

### Provider-specific settings

| Field | Type | Required | Default | Description |
|-------|------|----------|---------|-------------|
| `sso_issuer` | string | Yes (`oidc`, `vanguard`) | - | The issuer URL tokens must claim to come from, and the origin discovery runs against. Refused under `entra` (derived from the tenant) and `google` (fixed) so two sources of truth cannot disagree |
| `entra_tenant_id` | string | Yes (`entra`) | - | The Entra tenant this deployment accepts. The profile derives the issuer from it and checks the tenant claim on every token |
| `google_hosted_domain` | string | Yes (`google`) | - | The Workspace domain this deployment accepts. Required rather than defaulted: without it, any Google account in the world would be a valid login |
| `sso_endpoint_origins` | JSON array of strings | No (`oidc` only) | `[]` | HTTPS origins the discovered endpoints may use **in addition to** the issuer origin. Exists for AWS Cognito, whose hosted login domain is a different origin from the user-pool issuer, so a same-origin rule would refuse a correct deployment. Each entry must be a bare origin with no path, query, or fragment |

`sso_endpoint_origins` entries are parsed where they are used, not where they
are declared. A malformed entry fails with `expected origin failed HTTPS check`,
`failed bare-origin check`, or `failed nonblank check` — at settings load if the
break-glass overrides below are also configured, and otherwise at startup when
discovery runs. Either way the process does not serve traffic, but only the
first of those two is a settings-load failure.

### The redirect URI

The redirect URI ELSPETH presents is `public_base_url` plus the fixed callback
path `/api/auth/sso/callback`. It is not configurable. For
`public_base_url: https://elspeth.example.org` the value to register with the
provider is:

```
https://elspeth.example.org/api/auth/sso/callback
```

Providers match redirect URIs exactly, so a mismatched scheme, host, port, or
trailing slash is rejected by the provider at login time rather than by ELSPETH
at startup. Every profile requests the scopes `openid profile email` and pins
`RS256` for ID token signatures; the validator never reads the algorithm from
the token header.

### Break-glass endpoint overrides

Normal operation is discovery: ELSPETH fetches the provider's discovery
document and validates the endpoints it names against the profile's origin
policy. The four overrides below exist for the case where that document is
wrong or unreachable. They skip **discovery**, and with it two things that
only discovery does — see below — but not endpoint validation: whatever you
supply is still held to the same origin policy, and an endpoint outside it is
refused with `authorization_endpoint failed expected-origin check`.

Discovery is a hard dependency at startup. When it is not overridden and the
provider cannot be reached, the process exits with `FATAL: SSO discovery
failed`.

**What skipping discovery costs, and why these are not for permanent use.**
Discovery checks the exact issuer [at startup](../guides/identity-providers.md#the-task-starts-and-immediately-exits). With the
trio configured, the provider's document is never fetched, so that check never
runs, and the origin policy is the only remaining tie between the configured
issuer and the endpoints in use. Second, `sso_jwks_uri` becomes a fixed
address rather than one the provider publishes, so a provider that relocates
its JWKS endpoint breaks every login until the setting is edited by hand. ID
token validation is unaffected — issuer, audience, expiry and nonce are
checked on every token regardless.

Set them to survive a broken or unreachable document, then remove them. A
deployment that carries them permanently has traded a startup dependency it
can observe for two guarantees it no longer has, which is a worse trade than
the boot failure it avoids.

| Field | Type | Required | Default | Description |
|-------|------|----------|---------|-------------|
| `sso_authorization_endpoint` | string | No, all-or-none | - | Authorization endpoint, bypassing discovery |
| `sso_token_endpoint` | string | No, all-or-none | - | Token endpoint |
| `sso_jwks_uri` | string | No, all-or-none | - | JWKS URI |
| `sso_userinfo_endpoint` | string | No | - | Userinfo endpoint. Optional on top of the other three; only the `vanguard` profile calls userinfo during login |

The first three are all-or-none. A partial override would silently mix
operator-supplied and discovered endpoints, leaving which policy applied to
which URL dependent on which variables happened to be set, so the mixture is
refused:

```
sso endpoint overrides are all-or-none; missing: sso_jwks_uri, sso_token_endpoint
```

`sso_userinfo_endpoint` is not part of that trio, but it is not an override on
its own either — with no endpoints to pair it with there is nothing for it to
bypass discovery *for*:

```
sso_userinfo_endpoint requires the other sso endpoint overrides:
sso_authorization_endpoint, sso_token_endpoint, sso_jwks_uri
```

The overrides apply to every profile. Each is validated against the origin
policy of the profile in use — the issuer's origin for `oidc` and `vanguard`,
`https://login.microsoftonline.com` for `entra`, and Google's four published
origins for `google` — so a profile that derives its issuer rather than
stating it can still break the glass.

### Bootstrap, quotas, and identity lifecycle

| Field | Type | Required | Default | Description |
|-------|------|----------|---------|-------------|
| `sso_admin_subjects` | JSON array of strings | No | `[]` | Provider `sub` claims that may seed the first `admin` role at first login, and **only** while the container has zero active human admins. The gate is a live count re-evaluated at every login, not a record that a bootstrap has happened, so the list **re-arms** if the container ever returns to zero active human admins. Delete it once the first administrator is activated. Entries are matched exactly and are not validated at load |
| `quota_container_tokens_per_day` | int | No | - | Optional container-wide token ceiling, distinct from the per-identity default. Must be greater than 0. Configuring it turns the quota system on, so both `quota_default_*` settings are then required. Enforced for every chargeable LLM operation when configured |
| `quota_container_storage_bytes` | int | No | - | Optional container-wide storage ceiling over aggregate retained and reserved bytes across identities. Must be greater than 0. Configuring it turns the quota system on, so both `quota_default_*` settings are then required. Provisioned before serving; independent of the container token ceiling |
| `identity_dormancy_days` | int | No | `90` | Dormancy window for an activated identity (R9). A login by an `active` identity whose previous login is **older than** this many days drops it back to `pending` with `disable_reason='dormant'`, writes an `identity_disabled` audit row, and refuses the login at the admission gate; an administrator must re-activate it. A re-pend takes the identity's **admission**, not its roles, quota or org-tree edges — the same posture R3's rebound disable takes — so re-activating it restores the access it already held, whichever role the administrator picks (including `none`), and the `identity_activated` audit row names those retained roles in its metadata. Use `POST /api/auth/admin/roles/{role_id}/revoke` to remove one; activation is not a way to strip authority. Exactly this many days is still admitted. An identity that has never logged in (`last_login_at` is NULL — a pre-provisioned row) is not dormant, and becomes measurable from its second login. The **last active human administrator is exempt** (D34): they are not re-pended and their login proceeds, so a single-admin container cannot walk itself to zero administrators by being left alone; the exemption writes its own `auth_events` row (`identity_disabled` with `outcome='failure'` and `failure_category='dormancy_last_admin_exempt'`). Must be greater than 0 |
| `identity_pending_retention_days` | int | No | `90` | Retention for a never-activated pending identity. `POST /api/auth/admin/identities/purge-pending` reads this configured value, deletes at most 200 rows strictly older than the database-time cutoff, and records the exact deleted identities in the authentication audit trail. The request cannot override the setting. Must be greater than 0 |

Quota configuration accepts positive signed-64-bit integers through `2**63-1`.
The quota administration API returns quantities as decimal strings so browsers
do not round valid values; request bodies accept decimal strings across that
range and legacy exact JSON integers through `2**53-1`. Consumers must adapt
their response parsing. A revoked policy suspends new chargeable work rather
than granting an unlimited allowance; existing durable policies remain editable
even after their issuance defaults are removed.

If Composer refuses a request header before calling the provider SDK, the
audit records the refusal without a provider measurement. The attempt uses
zero tokens against the quota. Correct the header and retry. Once the SDK
starts, an error without usage data is recorded as unknown usage. It adds
nothing to the daily total and does not block further work. The daily total
counts only usage the provider reported, so calls still open can take it over
the limit, and a provider that never reports usage is not limited.

Storage usage includes retained run outputs and admitted output/stage reservations,
as well as uploaded blobs, across the identity's sessions. The container ceiling
uses the aggregate across identities. Archiving a session retains its run artifacts
and does not reclaim that allowance. Deleting an unneeded uploaded blob through
the file manager can free its own bytes; it does not delete generic run artifacts.
Those artifacts currently have no user-facing purge action. Ask an administrator
about raising the allowance or the deployment's supported retention procedures.
Do not delete database rows or backing files by hand to alter quota accounting.

Web execution refuses embedded storage that cannot obey these byte reservations:
local SQLite `database` sinks. Existing Web graphs using that mode must change
before they can run. Remote PostgreSQL sinks are unaffected by this storage
restriction, subject to the existing plugin policy and security restrictions.
Standalone CLI plugin behavior is unchanged.

Dormancy applies to both local and SSO identities. Administrator reactivation
starts a fresh dormancy window: the later of the previous login and activation
must exceed the configured number of days before the identity is re-pended.

An SSO first login lands **pending** and is activated by an administrator. The
provider verified who the person is; it did not decide whether this container
admits them. `sso_admin_subjects` is the one exception, and only for the first
administrator — a later listed subject logging into a container that already
has an active human admin follows the ordinary pending path.

That exception is scoped to the count, not to time: should the container fall
back to zero active human admins, a listed subject seeds themselves again on
their next login. Remove the setting once the first administrator exists.

`elspeth composer users bootstrap-admin` does the same job from the operator's
side and leaves no standing entry in the configuration, which makes it the
better of the two. It is not, however, a general recovery path: it calls the
same guarded method, so it is refused under the identical condition, and it
recovers only the zero-admin case — the same case in which the seed re-arms. A
deployment whose administrator row is active but whose administrator can no
longer authenticate is recoverable by neither, and needs direct work against
the sessions store. Keep more than one administrator activated.

### JWKS cache tuning

Applies to every identity provider. Defaults match the provider defaults and
most deployments should leave them alone.

| Field | Type | Required | Default | Description |
|-------|------|----------|---------|-------------|
| `jwks_cache_ttl_seconds` | int | No | `3600` | How long a successfully fetched key set is served before refresh. Minimum 1 |
| `jwks_failure_retry_seconds` | int | No | `300` | How long a failed fetch is throttled before the next attempt. Minimum 10 |
| `jwks_max_stale_seconds` | int | No | `86400` | Absolute authority of a cached key set, measured from the last successful, fully validated fetch. Failure retries never renew it. Minimum 1 |

Raising `jwks_failure_retry_seconds` lengthens the window in which stale keys
are served, which is safer during a brief provider outage. Lowering it shrinks
the blast radius of a sustained one. Its floor is 10 rather than 1 because the
throttle exists so that during an outage the first caller absorbs the HTTP
timeout and the rest short-circuit; a one-second window would let concurrent
logins re-hit the dead provider almost immediately.

---

## Secrets Settings

Configure how secrets (API keys, tokens) are loaded for the pipeline.

```yaml
secrets:
  source: keyvault
  vault_url: https://my-vault.vault.azure.net  # Must be literal URL, no ${VAR}
  mapping:
    AZURE_OPENAI_KEY: azure-openai-key
    AZURE_OPENAI_ENDPOINT: openai-endpoint
    ELSPETH_FINGERPRINT_KEY: elspeth-fingerprint-key
```

| Field | Type | Required | Default | Description |
|-------|------|----------|---------|-------------|
| `source` | string | No | `"env"` | Secret source: `env` or `keyvault` |
| `vault_url` | string | When `source: keyvault` | - | Azure Key Vault URL (must be literal HTTPS URL) |
| `mapping` | object | When `source: keyvault` | - | Env var name → Key Vault secret name |

Web deployments authorize Composer secret destinations with `secret_wiring_allowlist`. Azure Blob SAS and service-principal rules
name the secret, destination and exact HTTPS origin; managed-identity rules name `use_managed_identity` and the origin but omit
`secret`. Host case, port 443, a DNS trailing dot and one trailing slash normalize; other ports are preserved. User information,
wildcards, longer paths, queries and fragments are refused. Azure Blob requests go to the configured address only for all four sign-in methods.
Omit `origin` for every other option, including `connection_string`.

### Source Options

| Source | Behavior |
|--------|----------|
| `env` | Secrets come from environment variables, including those loaded from [a `.env` file](environment-variables.md#automatic-env-loading) (default) |
| `keyvault` | Secrets loaded from Azure Key Vault using explicit mapping |

**Important:** `vault_url` must be a **literal URL** like `https://my-vault.vault.azure.net`. Environment variable references like `${AZURE_KEYVAULT_URL}` are **not supported** because secrets must be loaded before environment variable resolution occurs.

### Authentication (Key Vault)

Uses Azure DefaultAzureCredential. By default it tries environment credentials
before workload identity, managed identity and developer tools such as Azure CLI.

### Examples

**Local Development:**

```yaml
# Use .env file for local development
secrets:
  source: env
```

**Production with Key Vault:**

```yaml
secrets:
  source: keyvault
  vault_url: https://prod-vault.vault.azure.net
  mapping:
    AZURE_OPENAI_KEY: azure-openai-api-key
    AZURE_OPENAI_ENDPOINT: azure-openai-endpoint
    ELSPETH_FINGERPRINT_KEY: elspeth-fingerprint-key
```

---

## Source Settings

Configures the pipeline's data sources. Every pipeline declares one or more
named sources under the `sources:` key; each entry maps a source name to a
source plugin configuration.

```yaml
sources:
  transactions:
    plugin: csv
    on_success: source_out    # Explicit output connection name
    options:
      path: data/input.csv
      schema:
        mode: fixed
        fields:
          - "id: int"
          - "amount: int"
      on_validation_failure: quarantine
```

Per-source fields:

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `plugin` | string | **Yes** | Plugin name: `csv`, `json`, `text`, `aws_s3`, `azure_blob`, `blob_rows`, `dataverse`, `llm`, `power_automate`, `"null"` |
| `on_success` | string | **Yes** | Connection name for source output (transforms reference this via `input`) |
| `options` | object | No | Plugin-specific configuration |

**`options.path` on the web surface.** For file sources (`csv`, `json`, `text`)
`path` is an ordinary filesystem path when the pipeline runs under the CLI. A
web-authored source instead references a file uploaded to the session:
`path: blob:<uuid>`, where the UUID identifies that session's uploaded blob.
Filesystem paths are not free-form on the web surface — a source may only read
from the session's own subtree of the deployment blob directory, and a request
without a session identity gets no readable local path at all — so referencing
the upload by its `blob:<uuid>` sentinel is the practical way to author a file
source there.

Source names are durable, audit-visible identifiers: they become DAG node IDs
and appear in audit records (`run_sources`, `source_node_id`). Names must be
lowercase, unique across all node names (transforms, gates, aggregations,
coalesce nodes, queues, sinks), must not start with `__`, and must not use
reserved edge labels.

The legacy singular `source:` key is deleted, not deprecated (ADR-025).
A configuration that supplies `source:` fails validation with an error
directing the operator to rewrite it as `sources: { <name>: { ... } }`.

### Available Source Plugins

| Plugin | Purpose |
|--------|---------|
| `csv` | Load from CSV file |
| `json` | Load from JSON file or JSONL |
| `text` | Load one output row per text line into a configured column |
| `aws_s3` | Load bounded CSV, JSON-array, or JSONL rows from one S3 object (see [web policy](#aws-s3-sink)) |
| `azure_blob` | Load from Azure Blob Storage |
| `dataverse` | Load from Microsoft Dataverse via OData v4 REST API |
| `blob_rows` | Emit one row per file with its payload reference and metadata |
| `llm` | Generate data with an LLM |
| `power_automate` | Read pages of rows from a [Power Automate flow](power-automate.md) |
| `"null"` | Empty source for resume |

If a key appears twice in one JSON object, `json`, `aws_s3` and `azure_blob` reject that line in JSON Lines or stop reading the array document.
The transform `blob_json_expand` refuses the row, and an `llm` step or source refuses the answer.

### CSV field and record limits

The `csv`, `azure_blob` and `aws_s3` sources accept up to 1,000,000
decoded characters in one CSV field. A doubled quote counts as one field
character. The local and Azure record limit is 10,000,000 decoded
characters including delimiters, quotes and embedded line breaks. The
final record terminator is excluded. S3 uses its own `max_record_chars`.

For an oversized field or record, the source drains the complete data
record, applies `on_validation_failure` and continues at the next record.
Split oversized fields or records before retrying.
After an oversize header or a quotation error the source cannot tell where
the next record begins, so it [stops there and says
so](#when-a-source-is-not-read-to-its-end). Local `skip_rows` counts a complete preamble
record as one skip even if it exceeds the size limits.

### Bytes that do not fit the encoding

With `hz`, `iso2022_*` or `utf-7`, a damaged shift sequence can hide line
ends. The source [stops at the first record it cannot decode](#when-a-source-is-not-read-to-its-end)
and names the line. It cannot reliably reconstruct the bytes of that record.

For other encodings, if a CSV record, a JSON line or a text line holds bytes
that are not valid in the configured `encoding`, the source normally refuses
that record alone, applies `on_validation_failure` and continues at the next
one. The reason names the
line and the encoding. The rejected row holds the bytes of the record in
`__raw_bytes_hex__`. Known limit: if the input is a pipe in UTF-16 or UTF-32
and its writer sends the byte-order mark in pieces, `__raw_bytes_hex__` can show
the bytes of such a record in the other byte order. A header with bytes that do
not fit the encoding gives no column names, so no row
of the file is read, and [the run says
so](#when-a-source-is-not-read-to-its-end).

- With `big5`, `big5hkscs`, `cp932`, `cp950` and `johab`, `__raw_bytes_hex__`
  can show another valid spelling of a character that stands beside the
  invalid bytes.
- In a UTF-16 or UTF-32 file, two stray bytes at different places turn all rows
  between them into one rejected record, and nothing shows that it was several.

### When a source is not read to its end

Some faults cost more than one record. The `csv`, `json`, `text`, `aws_s3` and
`azure_blob` sources stop where the rest of the input cannot be read:

- a quoted CSV field that is never closed, or text after a closing quote;
- a CSV header that cannot be read, or that gives two columns the same name;
- a JSON document that is not valid, that lacks the `data_key`, or that holds no
  array. A JSON document is one whole, so usually none of its rows is read;
- a file that the encoding refuses as a whole, such as `utf-16` without a
  byte-order mark (`azure_blob` reads a CSV file or JSON document without the
  mark as little-endian);
- a UTF-16 or UTF-32 file that ends in half a character, if that half belongs to
  a record. A byte is missing or one too many somewhere in the last record, and
  that record then holds everything after the place. A half character alone
  after the last line end is one rejected record, and the file was read to its
  end;
- a CSV file in which no line end is found, because the `encoding` does not fit
  the file or its lines end with another character than a line feed or carriage
  return. The header then takes in the whole file. It is recognised by control
  characters, line separators or unassigned characters in the column names. The
  configured delimiter does not count;
- a UTF-16 or UTF-32 file with a last CSV record or JSON line that was rejected,
  has no line end after it, and holds the byte of a line end in another
  character. Ordinary characters such as `上` hold that byte too, so a rejected
  last record with one of them is also reported as a stop. To avoid that, end
  the file with a line end.

The rows that were read before the stop are processed and written. The run does
not end as completed, also with `on_validation_failure: discard`:

| Rows that succeeded | Status | Exit code |
|---------------------|--------|-----------|
| at least one | `completed_with_failures` (`Run PARTIAL`) | 1 |
| none | `failed` (`Run FAILED`) | 2 |

With several sources, one that stopped early is enough; the others are read. The
closing line, the JSON events (`sources_cut_short`) and the run page name the
source, the reason, the line where the format has lines, and say that the rest
was not read. The audit database records the source as `cut_short` and names the
validation error that holds the reason. A pipeline that names such a run in
[`depends_on`](#pipeline-dependencies) does not start.

A valid file with no rows gives an `empty` run, exit code 0. An empty JSON
array (`[]`) is valid. A zero-byte `.json` document is invalid and the run fails.
When a live run or resume finishes, the console names each CSV, JSON, JSONL or
text output in write mode that received no rows and still has an earlier file
at its path, excluding shared and automatically numbered files.

If a CSV or text file is cut in the middle of its last value and the shorter
value still forms a valid row, the source accepts it. It cannot detect the cut.
It also cannot distinguish a header-only CSV file from a misread header made
up of ordinary characters or ending with a real line end.

### Multi-Source Pipelines

A run may declare multiple named sources. Cross-source ingest is sequential
by design: the engine iterates sources one at a time in YAML declaration
order. Declaration order is the determinism anchor — source iteration is not
concurrent, and a later source's rows are not admitted until the previous
source is exhausted. Every row carries durable per-source provenance:

- `source_node_id` — which source node the row entered from
- `source_row_index` — the row's position within its own source (restarts at 0 per source)
- `ingest_sequence` — the row's global admission position across all sources

Each source's schema is validated independently under its own contract;
contracts do not bleed between sources, and the per-source contract is
persisted in the `run_sources` audit table.

When two or more producers (for example, two sources) feed the same ordinary
processing node, the fan-in must be made explicit with a queue node (see
[Queue Settings](#queue-settings)); graph validation rejects implicit fan-in.
Sinks and coalesce nodes accept fan-in directly.

```yaml
sources:
  orders:
    plugin: csv
    on_success: inbound
    options:
      path: input/orders.csv
      on_validation_failure: discard
      schema:
        mode: observed
  refunds:
    plugin: csv
    on_success: inbound
    options:
      path: input/refunds.csv
      on_validation_failure: discard
      schema:
        mode: observed

queues:
  inbound: {}    # Both sources publish to 'inbound'; the queue makes the fan-in explicit

transforms:
  - name: normalize_rows
    plugin: passthrough
    input: inbound
    on_success: combined
    on_error: discard
    options:
      schema:
        mode: observed
```

Working examples: `examples/multi_source_queue/` (two sources fanning into a
shared transform path) and `examples/multi_flow/` (independent per-source
flows). Design rationale: ADR-025 (multi-source ingestion) and ADR-026
(durable token scheduler).

### Schema Options

```yaml
schema:
  mode: fixed          # fixed, flexible, or observed
  fields:
    - "id: int"       # Field name and type
    - "name: str"
    - "amount: float"
on_validation_failure: quarantine  # sink name or discard
```

| Schema Mode | Behavior |
|-------------|----------|
| `fixed` | Require exactly the specified fields (extras rejected) |
| `flexible` | At least these fields must be present (extras allowed) |
| `observed` | Infer schema from data (no explicit field definitions) |

At start and resume, ELSPETH checks a step's error output against the row
that entered the step. A failed batch sends each input row separately.
An error output can require a column that the step removes on success.
A rejected source row can have different columns from the accepted rows.

A row that does not fit the schema of its sink, or lacks a field that sink
requires, such as the `field` of a `text` sink, goes the way that the sink's
`on_write_failure` names: to that output, or it is dropped and counted as
failed. The other rows are written, and the run goes on. The audit record holds
the reason with the field and the error type, never the value. This holds for
every row, also for one that its source rejected; the record then holds both
reasons. To keep every rejected row, give the quarantine sink
`schema: {mode: observed}`. A required field that the source or a transform
guarantees and that is missing at the sink is a fault of ELSPETH and ends the
run.

An `observed` or `flexible` schema infers its contract from the first valid
row and holds at most 1024 fields in total. A `csv` source whose header (or
`columns`) is wider is refused at header read, before any row is ingested: the
run fails with "CSV header has N fields; observed and flexible schemas infer
at most 1024". To load it, declare
the schema with `mode: fixed` and list every column (a fixed schema rejects
undeclared columns, so it cannot list only the ones you need), or remove
columns before ingest.

### Schema Contracts (DAG Validation)

For observed schemas that still have field requirements, use contract fields:

```yaml
# Producer guarantees these fields will exist in output
schema:
  mode: observed
  guaranteed_fields: [customer_id, timestamp, amount]

# Consumer requires these fields in input
schema:
  mode: observed
  required_fields: [customer_id, amount]
```

| Field | Purpose |
|-------|---------|
| `guaranteed_fields` | Fields the producer guarantees will exist (for observed schemas) |
| `required_fields` | Fields the consumer requires in input (for observed schemas) |

A source rejects a row that lacks a guaranteed field: the row follows the source's `on_validation_failure`, and the run goes on. A field that is present with an empty or null value counts as present. A service that leaves null fields out of its records does not deliver them, so such a record lacks the field. A source with a fixed set of fields (`text`, `blob_rows`, `llm`) refuses a guarantee of any other field before a run.

A step that passes its rows on treats its own `schema` the same way. A row that arrives without a field that the step's `guaranteed_fields` promises, and that the step does not write itself, fails at that step and follows `on_error`; the run goes on. The reason is `missing_field`, or `contract_violation` if the step's `schema` also declares the field as required, because the row then does not fit the step's input. A step that makes several rows from one releases none of them. In an aggregation the whole batch follows `on_error`, and in a collector the whole group fails. Promise only what every row carries.

When the step declares every field it can add, the engine checks the remaining promises before calling the step. For example, `llm` makes no provider request for a row missing such a field. Its startup check still runs. A step such as `blob_csv_expand` can get a promised column from the document header, so the engine checks its output.

The DAG validates at construction time that upstream `guaranteed_fields` satisfy downstream `required_fields`. For explicit schemas (`mode: fixed` or `flexible`), declared fields are implicitly guaranteed, except optional ones (`amount: int?`).

### Field names in declarations

Every source normalizes its external headers to lowercase identifiers: spaces
and punctuation become `_`, a leading digit gains a `_` prefix and a Python
keyword a `_` suffix (`Name` → `name`, `First Name` → `first_name`, `class` →
`class_`). Rows are keyed by that normalized name; a source `field_mapping`
value is used as written.

A row LOOKUP resolves either spelling: an expression or template reading
`row['First Name']`, and a `field_mapper` mapping source, find `first_name`.
A DECLARATION does not. A name a node commits to before any row exists — a
transform, aggregation or sink `schema` field, `required_fields`,
`required_input_fields`, a column option such as `url_field`, `query_field`,
`blob_ref_field`, `value_field` or `group_by`, a `type_coerce` conversion's
`field`, a sink's custom `headers` key or dataverse `field_mapping` key, and a
created name such as a `value_transform` target or a `field_mapper` rename
target — must use the name rows carry. A declaration spelled by the header of
a field the row carries is refused with the source's remedy (`headers are
normalized to lowercase identifiers ('Name' -> 'name'). Declare 'name'`):

- at `elspeth validate` / build time wherever the upstream's declared schema
  proves it (a read needs a `fixed` upstream; a created name any upstream that
  declares its fields);
- otherwise per row: a transform or aggregation routes every such row to
  `on_error` with the reason `declared_field_is_header_spelling` (a read) or
  `target_is_header_spelling` (a created name), naming only the configured
  spelling and its normalized form; a sink ends the run with every token's
  outcome recorded, because refusing every row would hide the wrong setting.

A created name that is not a spelling of an arriving field (`Total`, or
`sci__rag_context` from an upstream `azure_ai_search` with `output_prefix: sci`) is unaffected, and so is
a rename that removes the field it respells (`field_mapper` `{name: Name}`
restores the header as the key).

---

## Queue Settings

Named pass-through scheduling queues, declared as DAG fan-in nodes. A queue is
required when multiple producers feed the same ordinary processing node;
without one, graph validation fails. Queues are coordination points only:
they do not merge row data, join source schemas, or alter token identity.

```yaml
queues:
  inbound:
    description: Fan-in point for orders and refunds   # optional
```

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `description` | string | No | Operator-facing description of the queue |

The queue's name is both its DAG node name and the connection name producers
publish to (`on_success: inbound`) and the consumer reads from
(`input: inbound`). Queue names follow the same rules as source names
(lowercase, globally unique, no reserved labels, no leading `__`) and cannot be `discard`.

---

## Sink Settings

Named output destinations. At least one required.
An output name cannot be `discard`; that exact word means no output on failure and gate routes.

```yaml
sinks:
  output:
    plugin: csv
    on_write_failure: discard
    options:
      path: output/results.csv
      collision_policy: fail_if_exists
      schema:
        mode: observed

  flagged:
    plugin: csv
    on_write_failure: quarantine
    options:
      path: output/flagged.csv
      collision_policy: fail_if_exists
      schema:
        mode: observed

  quarantine:
    plugin: csv
    on_write_failure: discard
    options:
      path: output/quarantine.csv
      collision_policy: fail_if_exists
      schema:
        mode: observed
```

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `plugin` | string | **Yes** | Plugin name: `csv`, `json`, `text`, `document`, `aws_s3`, `database`, `azure_blob`, `dataverse`, `power_automate` |
| `on_write_failure` | string | **Yes** | Handling of a row that the sink cannot write or that does not fit its schema: `discard` to drop with audit record, or a sink name to divert to a failsink |
| `options` | object | No | Plugin-specific configuration |

A failsink can also be a normal target of the same run. All its rows go to one
output, in every mode. For rows sent by `on_write_failure`, ELSPETH adds
`__diversion_reason`, `__diverted_from` and `__diversion_timestamp`.
ELSPETH checks the failsink's required names against the rows that can
reach the first output, including rows that fail its schema check.
The failsink checks those names on each enriched row.
For each refused row, your fields keep their names. ELSPETH adds `__fallback`
to each of its three names until it is free in that row. With normalized
headers and no suffixed input keys, if a row has a value in
`<name>__fallback`, that is ELSPETH’s value and `<name>` is yours.
On a second refusal, original headings retain the earlier details and the new
details use free headings with repeated `__fallback` suffixes.

A CSV failsink adds any new columns at the right of the header. Records that
lack those fields have empty cells there, including records already in the
file in `mode: append`.

When an output appends to a file that already exists, a direct row may
use an existing fallback column if its schema permits that field. This also
applies when another output created the file in the same run. A fixed schema
limits direct rows to its declared fields.

In a new local CSV file with an observed or flexible schema, the first ordinary
row that can be written sets the columns for ordinary rows. Later ordinary
rows with extra fields go to `on_write_failure` even if a rejected row has
already added columns for those fields. Rows sent by
`on_validation_failure` or `on_error` can add columns on the right, even when
the same output also receives ordinary rows. An unmapped field uses its own
name as the column heading, with `__fallback` added if that heading is taken.
Other records have empty cells in those columns. A refused row adds no
columns. A fixed schema still limits source and step failures to the
declared fields. Rows sent by another
output's `on_write_failure` can add columns even with a fixed schema.

For local, Azure Blob and S3 CSV outputs, map every field in a fixed or flexible schema (including optional fields) and every field in `required_fields` in `headers`, or use `headers: normalized`.
In a CSV `headers` mapping, do not rename a field to a name ending in
`__fallback` or to any of the three diversion names above. Settings checks
identify the output and the header to change. A field may keep its own name.

A failsink's own `on_write_failure` is always `discard`. A row that it cannot
write either, or that lacks a field its schema requires, is dropped and counted
as failed. The audit record holds the reason of both sinks, and the run goes on.

For local file sinks (`csv`, `json`, `text`), `options.collision_policy` can make output-path collisions explicit:

| Policy | Use with | Behavior |
|--------|----------|----------|
| `fail_if_exists` | `mode: write` | Refuse to write if the requested output path already exists |
| `auto_increment` | `mode: write` | Pick a free sibling path such as `results-1.json` |
| `append_or_create` | `mode: append` | Append to an existing output or create it if missing |

Before dependencies or rows run, ELSPETH checks every local append file, even an unused one, and asks you to repair an incompatible file or choose another output.

Without `collision_policy`, `mode: write` replaces an existing file. Choose
`fail_if_exists` or `auto_increment` to preserve earlier results.

**One path for two outputs.** Two outputs of one run may name the same local
file only if each uses `append_or_create` (all rows in one file) or
`auto_increment` (one numbered file each). Appending also needs one file format
for all of them. Any other choice would lose rows or fail during the run, so
ELSPETH refuses the settings before the run starts. Relative paths, `..` and symbolic links are resolved
for the comparison. Two `aws_s3` or `azure_blob` outputs always need different
objects. The audit export always needs its own path. One output can still receive rows from several steps and serve as the
`on_write_failure` destination of others.

**Not yet met in 0.8.22.** When two outputs take turns appending to one file,
the run can stop after some rows have been written. Use numbered files
(`auto_increment`) for both outputs or give each a separate path.

### Available Sink Plugins

| Plugin | Purpose |
|--------|---------|
| `csv` | Write to CSV file |
| `json` | Write to JSON file |
| `text` | Write one configured string field per row as canonical LF-delimited text |
| `document` | Write one string value as a whole document |
| `power_automate` | Send selected fields to a [Power Automate flow](power-automate.md) |
| `aws_s3` | Write one bounded cumulative CSV, JSON, or JSONL object to AWS S3 |
| `database` | Write to PostgreSQL or, on the CLI, SQLite using a [supported database URL](#database-urls) |
| `azure_blob` | Write to Azure Blob Storage |
| `dataverse` | Write to Microsoft Dataverse via OData v4 REST API; `elspeth resume` [looks up each open row](../runbooks/sink-effect-recovery.md#dataverse) before it sends it |

The `chroma_sink` sink was removed in 0.8.18; settings that name it are refused
as an unknown plugin.

The local `csv` sink writes each object or list as single-line JSON in one cell, for example `{"tags": ["a", "b"]}`.
Read the CSV record first, then parse that cell as JSON.

With `format: csv`, the `azure_blob` and `aws_s3` sinks also write objects and lists as single-line JSON in one cell, for example `[true, null]`.
Read the CSV record first, then parse that cell as JSON.

### Text sink contract

The `text` sink requires `path`, `schema`, and `field`. The named field must be
present on every accepted row and its value must already be a string; the sink
does not coerce other values. Embedded CR or LF characters are rejected so each
row remains exactly one record, and every written record ends with canonical LF.
Supported encodings are `utf-8`, `ascii`, `latin-1`, and `cp1252`.

Use `mode: append` with `collision_policy: append_or_create` to add to an
existing file. Before appending, ELSPETH verifies that existing bytes decode in
the configured encoding, contain no CR separators, and end on an LF record
boundary. `elspeth resume` does not need `mode: append`: a resumed run keeps the
configured mode. The text sink is not eligible as a generic failure sink because it
writes only one selected field and therefore cannot preserve an arbitrary
rejected row losslessly.

### AWS S3 sink

`aws_s3` writes one bounded S3 object per run — the accumulated rows serialized
as CSV, JSON, or JSONL. It has **no credential options**: the client is built
from the ordinary AWS default credential chain, so on ECS you grant the task
role access to the target prefix rather than configuring keys. The sink calls
`HeadObject` before `PutObject` — to reconcile an existing object against the
run's write plan — so the identity needs `s3:GetObject` as well as
`s3:PutObject` on the key it writes and `s3:ListBucket` on the bucket to distinguish an absent object.

```yaml
sinks:
  results:
    plugin: aws_s3
    on_write_failure: discard
    options:
      bucket: "${AWS_S3_RESULTS_BUCKET}"
      key: "exports/{{ run_id }}/results.csv"
      format: csv
      overwrite: false
      region_name: ap-southeast-2
      schema:
        mode: observed
```

| Option | Type | Required | Default | Description |
|--------|------|----------|---------|-------------|
| `bucket` | string | **Yes** | — | Bucket name or access-point identifier, at most 2048 characters |
| `key` | string | **Yes** | — | Object-key template, rendered once per run |
| `format` | `csv` \| `json` \| `jsonl` | No | `csv` | Serialization of the written object |
| `overwrite` | bool | No | `true` | Allow replacing an existing object at the rendered key |
| `csv_options.delimiter` | string | No | `,` | Single-character field delimiter (`format: csv`) |
| `csv_options.encoding` | string | No | `utf-8` | Output encoding (`format: csv`) |
| `csv_options.include_header` | bool | No | `true` | Write the CSV header record (`format: csv`) |
| `headers` | string or mapping | No | (normalized) | Use normalized names (default), `original`, or an explicit mapping. If a row adds an undeclared field without a mapping, the output follows `on_write_failure` for that row. |
| `region_name` | string | No | (AWS default resolution) | Signing-region override |
| `endpoint_url` | string | No | (AWS default) | S3-compatible HTTP endpoint. **CLI and batch runs only** — see below |
| `max_object_bytes` | int | No | `268435456` (256 MiB) | Cap on the serialized object; the ceiling is 1 GiB |
| `max_record_chars` | int | No | `1000000` | Cap on characters in one serialized record; the ceiling is 8000000 |

The `key` template is deliberately tiny: literal text plus `{{ run_id }}` and
`{{ timestamp }}`, and nothing else. Any other variable, expression, or
control-flow tag fails configuration with `key template may contain only literal
text and approved variables`. The template may be up to 4096 UTF-8 bytes and the
*rendered* key up to 1024. There is no per-row key — one run writes one object,
so `key` cannot depend on row data.

**Web policy.** Three rules apply to web-authored pipelines, and only the first
is a mere allowlist question:

- The **sink** is authorable from the Web Composer once the operator adds
  `sink:aws_s3` to `plugin_allowlist` — it is not in the required core
  authorization set (see [Web Plugin Policy](#web-plugin-policy)), so an
  unallowlisted deployment simply does not offer it.
- The **source** needs `source:aws_s3` in `plugin_allowlist` and a usable
  profile in `aws_s3_source_profiles`. Install the `aws` extra and set
  `AWS_REGION` or `AWS_DEFAULT_REGION` (both must agree if set).
  Select the `profile` and give a `key`
  relative to its prefix.
- `endpoint_url` is forbidden in web-authored options for **both** the source
  and the sink, because a custom storage endpoint redirects server-side requests
  to an author-chosen destination. Omit it and use operator-controlled AWS
  configuration.

---

## Transform Settings

Ordered list of transforms applied to each row. Each transform declares its position in the DAG via `input` (where data comes from) and `on_success` (where successful rows go).

```yaml
transforms:
  # field_mapper renames, selects, and drops fields. It computes nothing.
  - name: enricher
    plugin: field_mapper
    input: source_out
    on_success: naming_in
    on_error: quarantine
    options:
      schema:
        mode: observed
      mapping:
        given_name: first_name
        family_name: last_name
      required_input_fields: [given_name, family_name]  # Validated at DAG construction

  # value_transform computes new or replacement values from expressions.
  - name: compose_full_name
    plugin: value_transform
    input: naming_in
    on_success: output
    on_error: quarantine
    options:
      schema:
        mode: observed
      operations:
        - target: full_name
          expression: "row['first_name'] + ' ' + row['last_name']"
```

The split is not stylistic. `field_mapper` accepts `mapping` (singular) and
`select_only` — there is no `computed` key, and because plugin
options are validated with `extra: forbid`, an unknown key is a hard
configuration failure rather than an ignored one. Computing a value is
`value_transform`'s job: an ordered list of `operations`, each with a `target`
field and an `expression` in the
[restricted expression language](#expression-syntax). Operations are applied in
order on a working copy of the row, so a later operation sees the results of the
earlier ones.

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `name` | string | **Yes** | Unique node identifier (human-readable, used in audit trail) |
| `plugin` | string | **Yes** | Plugin name |
| `input` | string | **Yes** | Input connection published by an upstream step, source or queue |
| `on_success` | string | **Yes** | Where successful rows go (sink name or connection name for downstream node) |
| `on_error` | string | **Yes** | Sink name for rows that fail processing, `discard` or the join that closes this branch |
| `options` | object | No | Plugin-specific configuration |
| `options.required_input_fields` | list | No | Fields this transform requires in input (enables DAG validation) |

### Required Input Fields

Transforms can declare which fields they require, enabling the DAG to catch missing field errors at configuration time:

```yaml
transforms:
  - name: classify
    plugin: llm
    input: source_out
    on_success: output
    on_error: discard
    options:
      required_input_fields: [customer_id, message_text]
      # ... other options
```

For template-based transforms (like LLM transforms) the declaration is also what the template can see: the template's `row` holds exactly the declared fields (see **Template variables** below). Use `elspeth.core.templates.extract_jinja2_fields()` to discover which fields your template references:

```python
from elspeth.core.templates import extract_jinja2_fields

template = "Customer {{ row.customer_id }}: {{ row.message_text }}"
fields = extract_jinja2_fields(template)  # frozenset({'customer_id', 'message_text'})
# Add these to required_input_fields in your config
```

### LLM transform (`llm`)

One plugin, `llm`, covers every provider. `provider` selects the variant and
therefore which additional options are legal. Options are validated with
`extra: forbid`, so an option belonging to a different provider is rejected
rather than ignored.

Every variant also takes the ordinary transform options `schema` (**required**)
and `required_input_fields`. `required_input_fields` is not optional in
practice for this plugin: when `prompt_template` — or any query's
`input_fields`/`template` — references a row field that
`required_input_fields` does not declare, configuration fails with
`LLM prompt_template references row fields [...] but options.required_input_fields is not declared`.

Options common to all providers:

| Option | Type | Required | Default | Description |
|--------|------|----------|---------|-------------|
| `provider` | `azure` \| `openrouter` \| `bedrock` \| `gateway` | **Yes** | — | Provider variant |
| `prompt_template` | string or null | Conditional | (none) | Jinja2 prompt template; required for single-query mode and whenever a query omits its own `template`. May be omitted when every query supplies a template |
| `model` | string | provider-dependent | — | Model identifier; required for `openrouter`, `bedrock`, and `gateway` (a logical gateway alias), defaulted from `deployment_name` for `azure` |
| `pricing_model` | string or null | No | (none) | LiteLLM catalogue identity used for cost calculation without changing the routed model. For profile-bound nodes, configure this in the operator's `llm_profiles` entry; it cannot be overridden in node options |
| `system_prompt` | string | No | (none) | Optional system message |
| `temperature` | float or null | No | `null` | Sampling temperature, `0.0`–`2.0`. Omitted or `null` leaves the provider default. Explicit numbers are sent unchanged and must be supported by the model and reasoning mode. Before 0.8.5, non-Azure providers implicitly sent `0.0`; set `temperature: 0.0` explicitly to retain that request behavior where supported. |
| `max_tokens` | int | No | (provider default) | Maximum response tokens, from 1 to 9007199254740991 (up to 131072 for `gateway`). The `azure` provider sends it as `max_completion_tokens`, which also counts reasoning tokens |
| `response_field` | string | No | `llm_response` | Row field for the model response; must be a valid Python identifier |
| `queries` | list or mapping | No | (none) | Multi-query specs; omit for single-query mode |
| `query_input_mode` | `upstream` \| `ordered` | No | `upstream` | Query input binding mode; `ordered` requires uniquely named list-form queries and `pool_size: 1`, and permits explicit bindings to earlier outputs after declared shape and type validation. This is not prompt-shield or content-safety validation; when those checks are operator-required, dependent queries belong in separate LLM steps with the required checks between them |
| `lookup` | mapping | No | (none) | Lookup data made available to the template |
| `prompt_template_source` | string | No | (none) | Prompt-template file path recorded for audit; `null` when the template is inline |
| `system_prompt_source` | string | No | (none) | System-prompt file path recorded for audit |
| `lookup_source` | string | No | (none) | Lookup-data file path recorded for audit |
| `pool_size` | int | No | `1` | Concurrent in-flight requests; `1` is sequential and disables pooling |
| `min_dispatch_delay_ms` | int | No | `0` | Floor for the delay between dispatches |
| `max_dispatch_delay_ms` | int | No | `5000` | Ceiling for the delay between dispatches |
| `backoff_multiplier` | float | No | `2.0` | Delay multiplier applied on a capacity error; must be > 1 |
| `recovery_step_ms` | int | No | `50` | Delay reduction applied after a success |
| `max_capacity_retry_seconds` | int | No | `3600` | Per-row ceiling on retrying capacity errors (1 to 3600 seconds) |

**Not yet met in 0.8.22:** each engine retry gives the row a fresh wait for a busy or unavailable model service.

**When the model service gives no answer**, the row waits in this step and asks
again. Other rows stay where they are, and the run goes on afterwards.

- A row waits up to `max_capacity_retry_seconds` when the service refuses
  the key (401 or the gateway codes `inbound_authentication_failed` and
  `upstream_unauthorized`) or reports no credit (402). The step also reports
  no credit for a direct provider's 429 when the code is
  `insufficient_quota`, `credit_balance_exhausted`, `organization_spend_limit_exceeded`,
  `project_spend_limit_exceeded`, `api_key_spend_limit_exceeded` or `organization_usage_limit_exceeded`.
- When the service is busy or away (429, 502, 503, 521, 522, 523, 529, or it
  cannot be reached), the row waits up to `max_capacity_retry_seconds`.
  An HTTP 429 is always tried again within that time, whatever its text or any
  other error code in it says. **Not yet met in 0.8.22:**
  - A 429 whose compressed body cannot be unpacked. Azure ends the row at
    once, and the other services use the shorter limit for the fault of one
    request.
  - A 429 from OpenRouter or the gateway whose body repeats an image from the
    request. It ends the row at once. A 429 in the gateway's start-up check is
    not tried again if its body is too large or cannot be decoded.
  - A 502 or 503 from Azure or Bedrock whose text mentions a content policy or
    a context window. It ends the row at once.
  - A busy or unavailable service (429 or 503) that is reported as an error
    inside a 200. It is tried only `retry.max_attempts` times, and only once
    if the answer also gives `error` as its finish reason.
  - The row's limit when a row asks more questions than `pool_size` and
    `pool_size` is above 1. A question that has to wait for a free place starts
    its own time, so the row can take a multiple of the limit. The row can then
    be tried again, and questions already answered are asked and paid for
    again. Set `pool_size` to 1 or to at least the number of questions.
- For a gateway response without a gateway error code, the step retries
  only the statuses above plus 504 and 524. It treats 408, 500, 507 and 520
  as final on the first response. The gateway code `internal_error` is also final.
- Other retryable server errors or timeouts can be the fault of one
  request. The step tries at least three times and stops after ten minutes,
  unless the service also reports that it is away. With `pool_size` above 1
  the row waits up to `max_capacity_retry_seconds` here too.
- With `pool_size: 1` the pauses grow from one second to 30 seconds.

A row that is still without an answer goes to `on_error` with the reason
`retry_timeout`. The next row gets its own wait, even if the service still
refuses the key or reports no credit. `retry.max_attempts` does not limit these tries. It counts
answers that the step cannot use, such as text where JSON was asked for.
For a single question, a malformed answer after a wait gives the next attempt
a fresh wait, so three attempts with the default settings can hold the step
for about three hours on one row.
Stopping the run ends the wait at once.

A new run stops immediately if a model step's start-up check reports a
refused key or no credit. When a run continues after an interruption, it
repeats its start-up checks for either refusal or a retryable service failure.
While a later step is refused, each healthy model step before it makes one small, billable check per round.
Pauses grow from five seconds to five minutes. The checks do not count
against any row's time limit. You can stop the run at any time. Replay and verify use the
last complete round of checks.

**Not yet met in 0.8.22** — A model used as a source can still end the run
on a refused key or missing credit, even after another source has supplied
rows. A refused key stops the source immediately. For missing credit or a
busy service (429) the source gets only the configured retry attempts.

**Not yet met in 0.8.22** — The gateway does not pass on a report of missing
credit from the service behind it. The step follows the gateway's code.
`upstream_rate_limited` makes the row wait for a busy service and
`upstream_request_rejected` ends the row immediately.

The web server runs one pipeline at a time per process, so a run waiting for
its service holds up the runs behind it until it finishes or you stop it.

Pipeline Jinja templates reject power expressions (`**`). An `{% autoescape %}`
block accepts only a literal `true` or `false`; an expression in that position
is rejected during configuration validation.

Configuration validation also rejects a template whose own text makes it fail
on every row, so `elspeth validate` and the composer report it instead of the
run failing each row: an unknown filter or test name, including one inside
`{% if %}` or an inline `if` and one given by name to `map`, `select`,
`reject`, `selectattr` or `rejectattr`; and `truncate` arguments written as
literals that break its preconditions (a `length` shorter than `end`, a
negative `leeway`, a literal of the wrong type such as `end=None`). The same
checks apply to a RAG `query_template`.

A template failure that depends on the row fails that row with
`template_rendering_failed`. The reason names only the kind of failure, for
example `Template rendering failed: KeyError (message withheld: it can quote
row data)`, because Python's and Jinja's own messages can quote row values. A
template that uses up its CPU allowance fails the row with `Template exceeded
the CPU limit`.

Templates render in two reusable worker processes. The limits apply to the
render only, never to waiting for or starting a worker:

- **All workers busy.** A row waits for a free worker. Waiting never fails the
  row, however many rows are queued.
- **Worker start.** A new worker may take up to 60 seconds to start. That time
  is not charged to any row. A worker that does not start in time stops the
  run as an ELSPETH failure, because starting a worker is not row work.
- **Render time.** The 5-second wall clock starts when the row's request
  reaches a running worker. A render that exceeds it fails the row with
  `Template exceeded the execution time limit`.
- **Render CPU.** A render may use 2 CPU seconds, counted from when the worker
  receives the row's request until it replies. The time a worker waits between
  rows is not charged to any row. Under a finite hard CPU limit (`ulimit -t`),
  a reused worker whose total CPU leaves less than a render's 2 seconds is
  replaced by a new worker before the row renders. If even a new worker would
  get less, the run stops as an ELSPETH failure.
- **Worker lost.** A worker ended by a signal the row did not cause (the
  kernel's out-of-memory killer, an operator's `kill`, a crash) raises a
  retryable error, `Template worker was stopped by signal N`. The run's
  [retry settings](#retry-settings) retry the row on a new worker, in
  `elspeth run` and on a follower started with `elspeth join` alike, and the
  row goes to `on_error` only when the retries are used up. A multi-query LLM
  node with a `pool_size` above 1 retries the one query itself within
  `max_capacity_retry_seconds`. A worker that exits with no signal and no
  reply stops the run as an ELSPETH failure.

Stopping a run with Ctrl-C (SIGINT) or SIGTERM lets a template render already
in progress finish. systemd's default stop sends SIGTERM to every process in
the service, render workers included. The render worker ignores both signals
and leaves the stop to the run. The run ends in order as `interrupted`; a row
that was in work is kept undecided, and `elspeth resume` finishes it.

**Template variables.** A `prompt_template` sees two variables, `row` and
`lookup` (the configured lookup mapping). `row` holds the field values the node
declares in `required_input_fields`, and nothing else
([ADR-051](../architecture/adr/051-a-template-sees-only-its-declared-fields.md)):

| `required_input_fields` | `row` holds |
|---|---|
| a list, e.g. `[note, amount_usd]` | exactly those fields the row carries |
| `[]` (the opt-out) | every field of the row |
| omitted | no field |

The row is narrowed to the declaration before the template runs, so a field
the node does not declare cannot reach the prompt through any template form.
Within that:

- `row.name` and `row['name']` read a declared field by its normalized name,
  and `row['Original Header']` or `row['Name']` reads it by the source's
  original header. Configuration admits a read spelled as a header of a
  declared field (its normalized form is declared); whether a row's header is
  spelled that way is data, so a row whose header is spelled otherwise fails
  that row at render (`template_rendering_failed`, naming the spelling).
- `row.get('name')` returns a declared field, or `None` when the row does not
  carry it; `'name' in row` is `False` then.
- `{% for name in row %}`, `row | length`, `row | list`, `row | dictsort`,
  `row | items`, `row | tojson`, `dict(row)` and `**row` see the declared
  fields the row carries, and so does every other builtin filter applied to
  the row: it sees the same mapping `dict(row)` holds.
- `{{ row }}` prints that mapping, e.g. `{'note': 'first', 'amount_usd': 5}`,
  and `row | reverse` the list of field names in reverse order. A filter that
  returns a lazy sequence (`row | items`, `row | map(...)`) prints its
  iterator, as it does for any value: end it with `| list` to print the
  elements.

`row` has fields and one method, `get`. Every other attribute or item lookup
on `row` reads a field of that name: `row.keys` and `row.items` are fields,
not methods, so `row.keys()` calls the value of a field named `keys`. For the
field names use `row | list`, for name and value pairs `row | items | list`
or `row | dictsort`, and for a mapping `dict(row)`. `row.contract`, `row.to_dict`
and `row.to_checkpoint_format` are reserved names, not fields: read a column
with one of those names as `row['contract']`. The row object, its schema
contract and their methods are not reachable from a template. A lookup of a
declared field the row does not carry fails that row with
`template_rendering_failed` (`Undefined variable: the row has no field ...`).

Reading a field the node does not declare fails the row with
`template_rendering_failed` and its own reason, `Undeclared field: the template
reads 'secret', a field this node does not declare in required_input_fields`.
That includes `'secret' in row`, `row.get('secret', 'default')` and
`row.secret is defined`: a template cannot test for an undeclared field, only
for a declared field the row may not carry. The reason names the field only
when the template spells it out.

Configuration validation reports the reads it can see before the run, so they
do not fail every row: a literal read of an undeclared field (`row.secret` with
`required_input_fields: [note]`), and a computed key (`row[k]`, `row.get(k)`,
`row | attr(k)`), which names no field `required_input_fields` could cover. It
follows a row through aliases, containers, loops and macro arguments (a
declared parameter, its default, and the extra arguments a macro body reads as
`varargs` or `kwargs`). Validation follows each variable through every
assignment at once, not in template order, so a variable that is reassigned to
a container holding itself (`{% set a = {'k': row} %}` then
`{% set a = {'k': a} %}`) cannot be followed and is rejected as
`carrier-limit`; give the second value its own name. `required_input_fields: []`
opts out of these checks, and the template then sees the whole row.

Configuration also refuses a template that uses its row as an object, under
every declaration, `[]` included, because no declaration makes it work: a
call on a row field (`row.keys()`, `row.items()`, `row['keys']()`,
`row.note()`, calling an element of the row, `(row | first)()`, calling row
data — a field's value, an item or element of it, what a builtin filter or a
method builds from it, an operator over it, or a name every binding of which
is row data (`row.tags[0]()`, `(row.tags | select | first)()`,
`(row.note | upper)()`, `row.note.upper()()`,
`{% set m = row.tags %}{{ m[0]() }}`) — and calling
what `row.get('note')` returns, `row.get('note')()`, also when its default is
a row field, `row.get('note', row.id)()`),
`row.get` without a call (`{{ row.get }}`,
`{% set g = row.get %}`), and a reserved name in attribute form
(`row.contract`, `row.to_dict()`, `row | attr('contract')`). A method on a
value is not a row call: a field's value has its own methods
(`row.note.upper()`), and so does a value a builtin or a filter builds from
the whole row (`dict(row).items()`, `(row | list).count('note')`,
`(row | tojson).upper()`), which validates under `required_input_fields: []`.
Under a declared list the field check reads that method name as a field
(`dict(row).items` reads `items`) and refuses it unless it is declared, and a
multi-query template refuses these under every declaration. On a dict built
from the row, a name that is not a dict method reads a field, so
`dict(row).note()` is refused like `row.note()`. At render, a
reserved name the configuration check cannot follow fails the row with
`template_rendering_failed` (`Reserved row name: ...`). With
`required_input_fields` omitted, a single-query template that uses `row` as a
whole (`{{ row }}`, `row | dictsort`, `dict(row)`) is refused: its row would
hold no field.

In a multi-query template, `row` holds the query's `input_fields` variables and
`row.source_row`, the same view of the row narrowed to `required_input_fields`.
The same rules apply to reads through `row.source_row`, and a
`row.source_row.<column>` read must be listed in `required_input_fields`
itself: an `image_inputs` column is not in `row.source_row`. A query's `row`
is a plain mapping, so an `input_fields` variable may not be named
`source_row` or like a mapping method (`items`, `keys`, `values`, `get`,
`copy`, ...): `row.items` would find the method, not the variable.

The `<response_field>_variables_hash` an LLM node records is the SHA-256 of
what its template could see: the declared field values (for a query, its
variables and its `row.source_row`).

**RAG query templates.** A `query_template` on `azure_ai_search` sees `query` (the `query_field` value) and `row`, and the
rules above apply with one difference: `query_field` is always declared,
because the node reads it by its own option.

| `required_input_fields` | the query template's `row` holds |
|---|---|
| a list, e.g. `[topic]` | those fields and `query_field` |
| `[]` (the opt-out) | every field of the row |
| omitted | `query_field` only |

Configuration refuses a literal read outside that set, a computed key, a name
other than `query` or `row`, and fields declared beyond `query_field` when
the template never reads `row`; under every declaration it refuses the row
used as an object, as above. Declare only the fields the query uses: the
query field needs no declaration.

For `llm` sources and transforms, supply API keys sent as HTTP headers in
printable ASCII with no leading or trailing spaces. Check the resolved value
when a key comes from an environment variable or secret store.

`provider: azure` adds:

| Option | Type | Required | Default | Description |
|--------|------|----------|---------|-------------|
| `deployment_name` | string | **Yes** | — | Azure OpenAI deployment name; also the default `model` |
| `endpoint` | string | **Yes** | — | Azure OpenAI endpoint URL |
| `api_key` | string | **Yes** | — | Azure OpenAI API key. Unset `AZURE_OPENAI_AD_TOKEN` in the process running the source or transform. |
| `api_version` | string | No | `2024-10-21` | Azure API version. A dated version must be `2024-09-01-preview` or later — the first to define `max_completion_tokens`, which the provider always sends |
| `tracing` | mapping | No | (none) | Optional plugin-internal tracing (`langfuse` or `azure_ai`) |

`provider: bedrock` adds:

| Option | Type | Required | Default | Description |
|--------|------|----------|---------|-------------|
| `model` | string | **Yes** | — | LiteLLM Bedrock identifier in `bedrock/<model-id>` form |
| `region_name` | string | No | (AWS default resolution) | AWS signing-region override |
| `tracing` | mapping | No | (none) | Optional plugin-internal tracing (`langfuse` only) |

Bedrock uses the AWS default credential chain unless you supply
[explicit credentials](#aws-bedrock-llm).

`provider: openrouter` adds:

| Option | Type | Required | Default | Description |
|--------|------|----------|---------|-------------|
| `model` | string | **Yes** | — | Model identifier such as `anthropic/claude-sonnet-4.6`; must appear in the OpenRouter catalog while `base_url` is the canonical endpoint |
| `api_key` | string | **Yes** | — | OpenRouter API key |
| `base_url` | string | No | `https://openrouter.ai/api/v1` | API base URL; HTTPS is required except for loopback hosts |
| `timeout_seconds` | float | No | `60.0` | Positive wall-clock limit in seconds for the provider HTTP request only, including DNS, connect, TLS, send, headers and body; a redirect ends the request. Configure limiter waits under `rate_limit`. |
| `tracing` | mapping | No | (none) | Optional plugin-internal tracing (`langfuse` only; `azure_ai` is not supported for OpenRouter) |

```yaml
transforms:
  - name: classify_sentiment
    plugin: llm
    input: classify_in
    on_success: output
    on_error: quarantine
    options:
      provider: openrouter
      model: anthropic/claude-sonnet-4.6
      api_key: ${OPENROUTER_API_KEY}
      prompt_template: "Classify the sentiment of: {{ row.review_text }}"
      response_field: sentiment
      temperature: 0.0
      max_tokens: 200
      required_input_fields: [review_text]
      schema:
        mode: observed
```

Single-query mode writes three row fields plus any structured output fields: the response itself
(`<response_field>`), plus `<response_field>_usage` (token counts) and
`<response_field>_model` (the model that actually answered).

#### Multi-query (`queries`)

Supplying `queries` runs several questions per row against the one provider
binding. Two authoring forms are accepted: a **mapping** keyed by query name, or
a **list** in which each entry carries its own `name`.

The default `query_input_mode: upstream` binds every query to the original input
row. Use `query_input_mode: ordered` with uniquely named list-form queries and
`pool_size: 1` when a later query needs an earlier result. Its `input_fields`
must explicitly bind the exact generated output name; self/forward references
and generated-name collisions are rejected. Declare only original input fields
in `required_input_fields` and the input schema. `row.source_row` and image
inputs continue to read the original entry row.

Each query still makes a provider call. The node publishes one complete row
only after all queries succeed; terminal failure routes the original entry row
through `on_error`. Earlier calls remain audited and can incur charges. Recovery
is at the node boundary and can repeat earlier calls; there is no durable
mid-node resume or exactly-once provider guarantee. See
[Ordered LLM queries](../guides/ordered-llm-queries.md) for binding, retry and
recovery details.

| Field | Type | Required | Default | Description |
|-------|------|----------|---------|-------------|
| `name` | string | List form: **Yes**. Mapping form: no — the key supplies it | — | Query identifier; prefixes raw/operational fields and supplies the default structured-output stem |
| `input_fields` | mapping | **Yes** | — | Template variable name → row column name |
| `response_format` | `standard` \| `structured` | No | `standard` | `structured` enforces a JSON schema built from `output_fields` |
| `output_fields` | list | No | (none) | Typed structured-output definitions; omit for an unstructured response |
| `structured_output_prefix` | string or null | No | null | Structured row-field stem: null uses the query name; empty emits bare suffixes; an ASCII identifier of at most 64 characters emits `<stem>_<suffix>` |
| `template` | string | No | (the node's `prompt_template`) | Per-query Jinja2 template override |
| `max_tokens` | int | No | (the node's `max_tokens`) | Per-query override from 1 to 9007199254740991 (up to 131072 for `gateway`) |

Each `output_fields` entry:

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `suffix` | string | **Yes** | Response JSON key; the row column defaults to `<query_name>_<suffix>` and follows `structured_output_prefix` when supplied |
| `type` | `string` \| `integer` \| `number` \| `boolean` \| `enum` | **Yes** | Declared type, enforced against the response and declared as the output column's row type |
| `values` | list of strings | For `enum` only | Allowed values; required for `enum` and rejected for every other type |
| `nullable` | boolean | No; defaults to `false` | Also permit JSON `null`; the field's key must still be present |

Each `type` is bound to one row type, which is the output column's declared
type downstream: `integer` → int, `number` → float, `boolean` → bool,
`string` and `enum` → str. JSON has one number type, so the response is parsed
into that type: an `integer` returned as `5.0` arrives as `5` (a non-integral
value such as `3.5` fails the row), and a `number` returned as `7` arrives as
`7.0`. A boolean is never accepted as a number.

Set `nullable: true` when an unavailable value is a valid result, for example
`{suffix: score, type: number, nullable: true}`. This applies to single-query
and multi-query transforms and LLM sources. A present JSON `null` becomes
`None` in the row and retains the declared scalar type with nullable metadata.
A missing key still fails extraction. Without the option, or with `false`,
null remains invalid. For an enum, null is admitted in addition to the listed
strings; those strings remain unchanged.

Downstream expressions and schemas must handle the nullable value explicitly.
An authored required scalar declaration for the generated field must also set
`nullable: true`; `score: float?` permits both absence and null, whereas
`{name: score, type: float, required: true, nullable: true}` requires the key.
The output-field option requires a supporting runtime beginning with 0.8.9;
older runtimes reject the new configuration key. Existing configurations retain
their previous behavior. Changed plugin implementation hashes remain subject
to the existing resume/replay compatibility checks; this option does not
authorize resuming an old run with changed code.

A per-query `template` may not contain `{{interpretation:...}}` tokens —
interpretation review rewrites only the node-level `prompt_template`, so a token
here would survive to the run and fail as a Jinja error. A node-level reviewed
slot reaches only queries using that template. Composer rejects the slot at
staging if any query has its own template; place the reviewed term on a node
where all queries use the node-level template.

Each query contributes `<query_name>_<response_field>` plus
`<query_name>_<response_field>_usage` and `<query_name>_<response_field>_model`,
and each structured output field defaults to `<query_name>_<suffix>`.
`structured_output_prefix: ""` publishes bare suffixes; a nonempty override
publishes `<stem>_<suffix>`. The override changes neither provider JSON keys nor
raw/usage/model names. It is supported by multi-query transforms beginning with
0.8.9; older runtimes reject the key. It does not apply to LLM sources or single-query mode.

Structured final keys must be unique; `usage`, `model`, and `error` remain
reserved suffixes. Ordered mode rejects every generated-name collision. Any
non-null prefix override also opts upstream mode into that complete check for
**all** queries, including structured/raw/usage/model overlaps. With all overrides
omitted or null, upstream mode preserves its legacy operational and later-query
overwrite precedence. No trimming or name normalization is applied to an override.

```yaml
transforms:
  - name: assess_review
    plugin: llm
    input: assess_in
    on_success: output
    on_error: quarantine
    options:
      provider: openrouter
      model: anthropic/claude-sonnet-4.6
      api_key: ${OPENROUTER_API_KEY}
      prompt_template: "Assess this review: {{ row.review }}"
      max_capacity_retry_seconds: 3600
      required_input_fields: [review_text]
      schema:
        mode: observed
      queries:
        - name: quality
          input_fields:
            review: review_text
          response_format: structured
          output_fields:
            - suffix: score
              type: integer
            - suffix: band
              type: enum
              values: [low, medium, high]
            - suffix: rationale
              type: string
        - name: topic
          input_fields:
            review: review_text
          template: "Name the single main topic of: {{ row.review }}"
          max_tokens: 40
```

That node writes `quality_score`, `quality_band`, `quality_rationale`, and
`quality_llm_response` for the first query and `topic_llm_response` for the
second, plus the per-query metadata pair for each —
`quality_llm_response_usage`, `quality_llm_response_model`,
`topic_llm_response_usage`, and `topic_llm_response_model`.

#### Web-authored LLM nodes

The Web Composer places additional limits on these options.

| Option | Web policy |
|--------|------------|
| `base_url` | **Forbidden.** The `api_key` is resolved server-side, so an author-chosen base URL would direct a server-held bearer token to a destination the author picked — a credential-egress/SSRF path. Omit it to use the canonical OpenRouter endpoint; a private OpenAI-compatible gateway is an operator-controlled runtime concern. |
| `tracing` | **Forbidden.** Tracing can send server-held credentials and pipeline inputs or outputs to a configured destination. |

The plugin itself tolerates an HTTP loopback `base_url` so the shipped local-dev
examples run under the CLI. That single-machine threat model does not hold for a
hosted server, which is why the web boundary pins `base_url` separately.

### Available Transform Plugins

| Plugin | Purpose |
|--------|---------|
| `azure_document_intelligence` | Enrich rows with Azure AI Document Intelligence extraction |
| `azure_content_understanding` | Enrich rows with an Azure AI Content Understanding analyzer (documents, images, audio, video) |
| `blob_fetch` | Fetch an operator-authorised remote document into the run payload store |
| `blob_csv_expand` | Expand a payload-store CSV blob into output rows |
| `blob_json_expand` | Emit one row per JSON record |
| `blob_text_expand` | Emit one row per text line or chunk |
| `line_explode` | Split a string field into one row per line |
| `type_coerce` | Convert specified fields to declared types |
| `passthrough` | Pass rows unchanged |
| `field_mapper` | Rename, select, and drop fields (renaming only — it computes nothing) |
| `value_transform` | Compute new or replacement field values from expressions |
| `truncate` | Limit string field lengths |
| `keyword_filter` | Filter rows by regex patterns |
| `json_explode` | Expand list-valued fields to multiple rows |
| `batch_stats` | Compute statistics over a batch, optionally one row per `group_by` value |
| `batch_classifier_metrics` | Compute a confusion matrix and F-scores |
| `batch_data_quality_report` | Report field quality counts and rates |
| `batch_drift_compare` | Compare baseline and current distributions |
| `batch_effect_size` | Compute effect sizes for variant comparisons |
| `batch_experiment_compare` | Compare variant means |
| `batch_outlier_annotator` | Annotate outliers using standard and robust z-scores |
| `batch_paired_preference` | Compare paired variant scores |
| `batch_threshold_summary` | Report threshold match counts and rates |
| `batch_top_k` | Report the most frequent scalar values |
| `batch_replicate` | Batch deaggregation; configure as an aggregation with `output_mode: transform` |
| `batch_distribution_profile` | Numeric-only batch distribution statistics; use `batch_top_k` for categorical counts/frequencies |
| `batch_rank` | Add each row's rank and percentile of a numeric field within its batch, keeping every row; supports `output_mode: passthrough` |
| `batch_duplicate_annotator` | Annotate every exact duplicate participant across selected string fields in one finite complete source; requires EOF-only aggregation and supports `output_mode: passthrough` ([admission guide](../guides/ordered-llm-queries.md#checking-the-completed-result)) |
| `report_assemble` | Assemble a batch of text rows into one report/text row with pagination metadata |
| `web_scrape` | HTML content extraction with SSRF prevention |
| `llm` | Unified LLM transform (azure/openrouter/bedrock/gateway providers, single/multi-query) |
| `azure_content_safety` | Detect harmful content via Azure AI |
| `azure_prompt_shield` | Detect prompt injection via Azure AI |
| `aws_bedrock_content_safety` | Detect configured harmful-content categories through Bedrock Guardrails |
| `aws_bedrock_prompt_shield` | Detect prompt attacks through Bedrock Guardrails |
| `aws_textract_document_analysis` | Extract text, tables, forms, and layout from S3-hosted documents through Amazon Textract |
| `aws_textract_inline_analysis` | Synchronously analyze payload-store documents (managed blobs) through Amazon Textract `AnalyzeDocument` |
| `pdf_rasterize` | Render each page of a payload-store PDF into a PNG payload, one output row per page — the on-ramp for multipage PDFs into `aws_textract_inline_analysis` |
| `azure_ai_search` | Azure RAG: enriches rows with ranked, cited context from an existing Azure AI Search index ([example](../../examples/azure_search_rag/README.md)); the only retrieval transform since 0.8.18 removed the Chroma-backed `rag_retrieval` |
| `reference_join` | Add named fields through one or several independent lookups against configuration-bound reference tables (`reference_file` on the CLI, an `inline_content` blob on the web) — fixed at run start, never read at row time |
| `file_inject` | Write the whole content of configuration-bound files into row fields, either every file on every row or one file chosen by a row value (`content_file` on the CLI, an uploaded `inline_content` blob on the web) — fixed at run start, never read at row time ([options](#bound-files-as-row-fields)) |

### Multiple reference lookups

Use `tables` to name each reference table once and `lookups` to select the
matches and fields to add. Several lookups can share a table. This transform
fragment assumes the pipeline also defines a sink named `quarantine`:

```yaml
name: enrich_order
plugin: reference_join
input: orders
on_success: enriched_orders
on_error: quarantine
options:
  schema: {mode: observed}
  tables:
    products:
      reference_file: products.csv
      reference_format: csv
    regions:
      reference_file: regions.csv
      reference_format: csv
  lookups:
    - table: products
      key_field: product_code
      reference_key_name: sku
      output:
        product_description: "ref['description']"
      on_miss: default
      default_values:
        product_description: Unknown product
    - table: products
      key_field: product_code
      reference_key_name: sku
      output:
        product_price: "ref['price']"
      on_miss: fail
    - table: regions
      key_field: postcode
      reference_key_name: postcode
      output:
        region: "ref['region']"
      on_miss: fail
```

File paths resolve relative to the settings file and must stay inside its
directory. In Composer, wire an uploaded table into
`node:<node_id>.options.tables.<table_name>.reference_content` and set
`reference_format` explicitly. `reference_content` can also hold inline CSV
text or JSON array text. CSV values remain strings; convert numeric output
explicitly with `type_coerce` when a downstream consumer requires numbers.

Loaders that expand environment variables reject `${VAR}` placeholders in
inline reference text before expansion. Reference files and Composer uploads
preserve that text literally.

Each lookup reads the original input row. Its `output` map names distinct
fields to add; output names cannot be reused by another lookup or read as
another lookup's key. Use separate nodes for chained lookups. Existing
single-table options remain supported, but cannot be mixed with `tables` and
`lookups`.

`on_miss: default` writes the configured `default_values` for unresolved output
fields. `on_miss: "null"` (quoted) writes null instead. The default, `on_miss: fail`, sends
the whole original row through the node's `on_error`; point that connection at
a quarantine sink to retain it. A later failed lookup never emits earlier
enrichment downstream. Audit metadata identifies the failed lookup by its
zero-based list position and table name without recording the row's key value.

Malformed or empty tables, duplicate reference keys, invalid expressions, and
missing files fail configuration loading. They are not missing matches and
cannot be hidden by a default. Output field collisions are rejected by the
normal pipeline checks. There is no fixed lookup-count limit; the combined
materialized indexes must fit the node's cell and byte safeguards.

### Bound files as row fields

`file_inject` writes the whole content of one or more files into row fields.
Use it when a later step, usually an LLM prompt, needs a document that depends
on the row or is the same for every row. To take one record out of a keyed
table, use `reference_join`.

`mode` is required and has no default. `mode: select` writes the one entry
whose name equals the row's `key_field` value. This fragment assumes the
pipeline also defines a sink named `quarantine`:

```yaml
name: attach_guidance
plugin: file_inject
input: tickets
on_success: with_guidance
on_error: quarantine
options:
  schema: {mode: observed}
  mode: select
  key_field: type
  output_field: guidance
  on_miss: fail
  files:
    "A": {content_file: guidance_a.md, format: text}
    "B": {content_file: guidance_b.json, format: json, data_key: rubric}
    "C": {content_file: guidance_c.csv, format: csv}
```

`mode: all` writes every entry onto every row, each to its own field. A single
unconditional file is `mode: all` with one entry:

```yaml
name: attach_policy
plugin: file_inject
input: tickets
on_success: with_policy
on_error: quarantine
options:
  schema: {mode: observed}
  mode: all
  files:
    "policy": {content_file: policy.md, format: text, output_field: policy_text}
    "examples": {content_file: examples.csv, format: csv, output_field: examples}
```

Top-level options:

| Option | Mode | Meaning |
| ------ | ---- | ------- |
| `mode` | both | `select` or `all`. Required. |
| `files` | both | Entry name → entry. At least one entry. |
| `key_field` | `select` | Row field whose value names the entry. Required. |
| `output_field` | `select` | New row field the selected content is written to. Required. |
| `on_miss` | `select` | `fail` (default), `"null"`, or `default`. Quote `"null"`: a bare YAML `null` means unset, which is `fail`. |
| `default_content` | `select` | Value written on a miss when `on_miss: default`. Required then, refused otherwise. Not available in Composer. |

Options of each `files` entry:

| Option | Meaning |
| ------ | ------- |
| `content_file` | CLI settings files only. Path relative to the settings file; must stay inside its directory. Read as UTF-8 when the settings load. |
| `content` | The file's text, written inline. Give `content` or `content_file`, not both. In Composer this is where an uploaded file is attached. |
| `format` | `text`, `json`, `jsonl`, or `csv`. Required; never inferred from the file name. |
| `data_key` | `json` only. Write this member of the file's top-level object instead of the whole value. |
| `delimiter` | `csv` only. One character, default `,`. |
| `output_field` | `all` only, and required there: the new row field this entry is written to. |

The loader also writes `content_source`, the original path, beside each
materialized `content`. It appears in diagnostics; do not set it.

Entry names must be non-empty strings with no leading or trailing whitespace.
A name YAML reads as a string, such as `A`, may be left unquoted. One it reads
as another type, such as `1` or `true`, is refused unless quoted, so quoting
every name is the safe habit. In `select` they are the key values and are
compared exactly: no trimming, no case folding, no coercion. A row value `1`
does not match an entry named `"1"`. In `all` they are labels.

| `format` | Value written | Rules |
| -------- | ------------- | ----- |
| `text` | The whole content as one string. Nothing is trimmed; a leading byte-order mark is kept. Line endings depend on how the file was bound, as described below. | None. |
| `json` | The parsed value: an object, an array, or a scalar. With `data_key`, that member. | `NaN`, `Infinity`, and numbers that overflow are refused, as are integers outside the JSON safe range (see below), duplicate object members, and empty content. `data_key` needs a top-level object that has the member. |
| `jsonl` | A list with one parsed value per non-blank line. | The `json` rules apply to each line. |
| `csv` | A list with one object per data row, keyed by the header. Cells stay strings. | A header row is required; there is no headerless form. Empty or duplicate header names are refused, and so is a data row with more or fewer cells than the header. |

For `json`, `jsonl`, and `csv` a leading byte-order mark is removed before
parsing. There is no `encoding` option: `content_file` is read as UTF-8.

Line endings in a `text` value differ between the two ways of binding a file:

- A `content_file` in a CLI settings file is read in text mode, so every
  Windows (`\r\n`) or old Mac (`\r`) line ending becomes `\n`.
- A file uploaded in Composer is written exactly as uploaded, so `\r\n`
  stays `\r\n`.

The same file can therefore produce a different `text` value, and a different
row hash, on the CLI and in Composer. Save the file with `\n` line endings if
that matters. The structured formats are not affected: `json`, `jsonl`, and
`csv` read every line ending alike.

An empty file behaves differently per format:

| `format` | Empty content |
| -------- | ------------- |
| `text` | Writes the empty string `""`. |
| `jsonl` | Writes the empty list `[]`. A file of only blank lines does the same. |
| `json` | Refused: the format needs one JSON value. |
| `csv` | Refused: a header row is required. A header with no data rows writes `[]`. |

Each written field is declared in the node's output schema and guaranteed on
every row the node emits, so a downstream node may name it in
`required_input_fields`:

- In `all`, a `text` entry declares `str`; any other format declares `any`.
- In `select`, the field is `str` when every entry is `text` and
  `default_content`, if set, is a string. Otherwise it is `any`. It is nullable
  when `on_miss: "null"`.
- In either mode a field is nullable when a bound JSON value is itself `null`.

You may declare a written field in the node's `schema`. The declaration is
checked against what the bound content can produce and refused when it is
wrong; it must be `required`.

In `select`, a row's outcome depends on its key:

| Row | Result |
| --- | ------ |
| Key names an entry | That entry's value is written. |
| Key is a string naming no entry | `on_miss: fail` sends the original row through the node's `on_error`. `on_miss: "null"` writes null. `on_miss: default` writes `default_content`. |
| `key_field` is absent | Row error under every `on_miss`. |
| Key is not a string, including null | Row error under every `on_miss`. |

A row that already carries an output field is a row error in both modes;
`file_inject` never overwrites an arriving field. Error reasons name the field
and, for a miss, the entry names. They never contain the row's value or any
file content. `on_miss: fail` is the default because a row without its document
looks like any other row at a sink.

These are refused when the configuration is validated, before any row is
processed:

- a `content_file` that is missing, is a directory, is not UTF-8 text, resolves
  outside the settings directory, or is given together with `content`;
- an entry with neither `content` nor `content_file`, or with no `format`;
- content that does not parse under its `format`;
- a value a row cannot carry, in any format and in `default_content`: an
  integer outside the JSON safe range of ±(2^53 − 1), which is
  ±9,007,199,254,740,991, or text holding a character that cannot be encoded
  as UTF-8 (a lone surrogate, which a JSON `\ud800` escape can produce). Write
  a large identifier as a string, in quotes;
- `data_key` on a format other than `json`, or a `delimiter` other than the
  default `,` on a format other than `csv`;
- a `delimiter` that is not exactly one character, or is a double quote or a
  line break;
- an entry name that is not a string, is empty, or has leading or trailing
  whitespace;
- an option that belongs to the other mode: `key_field`, top-level
  `output_field`, `on_miss`, or `default_content` in `all`; an entry-level
  `output_field` in `select`;
- a missing `key_field` or `output_field` in `select`, or an entry without
  `output_field` in `all`;
- two entries writing the same `output_field`;
- an `output_field` that equals `key_field` or is named in the node's
  `required_input_fields`;
- `on_miss: default` without `default_content`, `default_content` under any
  other `on_miss`, or a `default_content` that is not plain JSON data;
- an unknown option, such as `encoding`;
- content over the limits below.

Limits:

| Limit | Value |
| ----- | ----- |
| Parsed value of one entry | 16 MiB |
| Parsed values of one node, all entries plus `default_content` | 64 MiB |
| JSON nesting, in `json`, each `jsonl` line, and `default_content` | 100 levels |
| One CSV cell | 131,072 characters (Python's per-cell limit). Put longer text in a `text` or `json` file. |
| Composer attachment | 256 KiB per file and 4 MiB across all inline attachments in the pipeline, counting a file once for each place it is bound |

The per-node limit counts every entry in both modes. In `all` that total is
added to every row, so keep bound files small.

The content is part of the node's configuration. It is fixed when the settings
load, and the transform opens no file while rows are processed. Because it is
in the node's options it is also in the run's topology hash: if a bound file is
edited between a run and its resume, the resume is refused with "Pipeline
configuration changed since checkpoint was created". Replay and verify use the
content recorded with the original run and do not read the file.

Loaders that expand environment variables reject `${VAR}` placeholders in
inline `content` and in `default_content` before expansion. Text read from a
`content_file` or a Composer upload is kept literally.

In Composer, `content` must be a file the user uploaded, attached at
`node:<node_id>.options.files.<entry_name>.content`. Anything else there is
refused, including in imported YAML: literal text, a file the planner created,
a file a pipeline wrote as output and a session-fork copy of either file.
To change the content, upload the new file and connect it with
`wire_blob_inline_ref`. Composer leaves the original upload intact.
`default_content` is refused in any form.

An upload can only be attached to an entry whose name starts with a letter or
`_` and contains only letters, digits, `_` and `-` (`[A-Za-z_][A-Za-z0-9_-]*`),
so in Composer every entry name must have that form, in both modes. Names such
as `v1.2`, `Type A` or `2024` are refused. In `mode: select` the entry name is
the value rows are matched on, so a key column with values of another form
cannot be matched as it stands: add a step before `file_inject` that maps those
values to names of that form. Renaming an entry changes which rows match it.
See
[Attach uploaded files to rows](../guides/user-manual.md#attach-uploaded-files-to-rows)
in the user manual. A settings file run from the CLI is not restricted this
way. The [`file_inject` example](../../examples/file_inject/README.md) has
runnable settings for both modes and for a miss.

### AWS Bedrock LLM

Bedrock uses LiteLLM. With no credential option set it authenticates through
the ordinary AWS default credential chain — on ECS, grant Bedrock permissions
to the task role and configure no keys at all. That remains the recommended
deployment shape.

Where a task role is not available, the `bedrock` provider (on both the `llm`
transform and the `llm` source) accepts exactly one explicit credential:

| Option | Meaning |
| ------ | ------- |
| `api_key` | An Amazon Bedrock API key, sent as a bearer token. Mutually exclusive with the three options below. |
| `aws_access_key_id`, `aws_secret_access_key` | A static IAM credential pair; required together. |
| `aws_session_token` | Supply alongside the pair for temporary credentials. An explicit pair does not inherit `AWS_SESSION_TOKEN`. |

Supply explicit credentials through environment references such as
`${AWS_BEARER_TOKEN_BEDROCK}` in batch/CLI settings. In Web Composer select an
operator profile. A profile can reference a Bedrock API key with
`credential_scope` and `credential_ref`. An IAM pair requires explicit
batch/CLI options. Credential values are fingerprinted,
never stored, and never enter the recorded LLM call. A value beginning
`os.environ/` is refused.

An explicit IAM pair conflicts with a nonempty `AWS_BEARER_TOKEN_BEDROCK`.
Unset that variable when using the pair. An explicit Bedrock `api_key`
takes precedence over the environment token. [Web LLM profiles](environment-variables.md#web-llm-configuration)
support the default credential chain or an API key reference.

Bedrock also checks the environment settings LiteLLM can use for request
headers. If validation reports an invalid header, correct or unset the named
variable, including any shared `OPENAI_*` or `LITELLM_*` setting it identifies.

```yaml
transforms:
  - name: classify_with_bedrock
    plugin: llm
    input: classify_in
    on_success: output
    on_error: discard
    options:
      provider: bedrock
      model: bedrock/anthropic.claude-3-5-sonnet-20240620-v1:0
      region_name: ap-southeast-2
      prompt_template: "Classify: {{ row.text }}"
      required_input_fields: [text]
      schema:
        mode: observed
```

### Custom OpenAI-compatible endpoints

The `llm` transform's OpenRouter provider is a plain OpenAI Chat Completions
client. Overriding its `base_url` points it at any other endpoint that speaks the
same shape — a self-hosted proxy, an agency translation layer, an ELSPETH LLM
compatibility gateway, or a local development server. No gateway-specific
option is involved.

```yaml
transforms:
  - name: classify
    plugin: llm
    input: classify_in
    on_success: output
    on_error: discard
    options:
      provider: openrouter
      base_url: https://gateway.internal.example.gov.au/v1
      api_key: ${LLM_GATEWAY_BEARER}
      model: openai/gpt-4o
      prompt_template: "Classify: {{ row.text }}"
      required_input_fields: [text]
      schema:
        mode: observed
```

`base_url` must be HTTPS, carry no embedded user information, and default to
`https://openrouter.ai/api/v1` when omitted. HTTP is permitted only for a
loopback host, so the shipped local ChaosLLM example
(`http://127.0.0.1:8199/v1`) validates; the bearer never leaves the machine
in that case.

The `model` value is interpreted by whichever endpoint you configured. When
`base_url` is left at the OpenRouter default, `model` is checked against the
OpenRouter catalogue; when you override `base_url`, that check is dropped,
because the endpoint — not OpenRouter — owns the model identifiers.

### The `gateway` provider

`provider: gateway` targets the ELSPETH LLM compatibility gateway
specifically. It adds startup capability preflight and exact envelope error
codes on top of what `base_url` pointing gives you.

```yaml
transforms:
  - name: classify
    plugin: llm
    input: classify_in
    on_success: output
    on_error: discard
    options:
      provider: gateway
      endpoint: https://gateway.internal.example.gov.au/v1
      api_key: ${LLM_GATEWAY_BEARER}
      model: standard
      contract_major: 1
      required_capabilities: [text, json_schema, usage]
      prompt_template: "Classify: {{ row.text }}"
      required_input_fields: [text]
      schema:
        mode: observed
```

| Option | Notes |
|--------|-------|
| `endpoint` | Gateway base URL; must end with `/v1`. HTTPS, or HTTP against the literal `127.0.0.1` loopback host only. No query string or fragment. |
| `api_key` | Static inbound bearer the gateway expects. |
| `model` | A **logical alias** the gateway resolves server-side, not a raw upstream model id. There is no local catalogue to check it against; the gateway's readiness document is the authority. |
| `contract_major` | Wire contract major version this configuration expects. Only `1` is supported. |
| `required_capabilities` | Closed set: `text`, `tools`, `json_object`, `json_schema`, `seed`, `usage`. Checked at startup against what the gateway declares. |

At startup the provider reads `/readyz` and verifies the contract major, the
adapter identity, the model alias, and every required capability, then runs
one bounded real completion — a readiness document alone is not accepted as
health. A gateway whose adapter cannot do JSON Schema therefore fails the run
at boot rather than per row. Gateway error codes (`invalid_request`,
`contract_mismatch`, `model_not_allowed`, `capability_unsupported`,
`upstream_unauthorized`, and the rest) map to definite retryable or
non-retryable outcomes instead of being inferred from an HTTP status.

Before pointing a pipeline at any endpoint you do not operate, read
[Custom LLM Endpoints](environment-variables.md#custom-llm-endpoints) — it
sets out what ELSPETH can and cannot tell you about the endpoint you chose.

### AWS Bedrock Guardrail shields

CLI and batch pipelines use an explicit trained-operator binding. The Guardrail
identifier, immutable numeric version, region, fields, and schema are required;
there are no access-key or endpoint options. Prompt shielding always evaluates
content as `INPUT`. Content safety accepts `source: INPUT` for inbound text or
`source: OUTPUT` for generated text.

```yaml
transforms:
  - name: screen_prompt
    plugin: aws_bedrock_prompt_shield
    input: prompt_in
    on_success: generation_in
    on_error: blocked
    options:
      guardrail_identifier: operatorpromptguardrail
      guardrail_version: "7"
      region: ap-southeast-2
      fields: [prompt]
      schema:
        mode: observed

  - name: screen_generated_text
    plugin: aws_bedrock_content_safety
    input: generated_in
    on_success: output
    on_error: blocked
    options:
      guardrail_identifier: operatorcontentguardrail
      guardrail_version: "4"
      region: ap-southeast-2
      fields: [response]
      source: OUTPUT
      schema:
        mode: observed
```

All text in each configured field, including text inside a list or object,
must receive an explicit safe result; a field with an unreadable part fails
its row. A field with no text is recorded without a service call. A detect-only
positive is blocked even when the top-level Guardrail action is `NONE`, and an
intervention, service failure, or malformed response also fails closed without
including provider-generated text in row data or error details.

Each text part uses one request from the filter's rate limit. Each AWS retry
uses another. Waiting for capacity does not count towards
`row_deadline_seconds` (default `300`, must be positive), which bounds how long a row
may keep starting Guardrail calls. A field still unscanned when the deadline
passes fails the row closed as `retry_timeout` / `row_deadline_exceeded`.
Throttling, 5xx and transport failures are handed to the engine retry policy,
which re-runs every configured field under a new attempt; each call from the
failed attempt stays recorded against that attempt. Web Composer sessions do
not expose this option and use the default.

**Not yet met in 0.8.22:** a malformed response that the AWS library itself
cannot read, for example a body that is not valid UTF-8, ends the run instead
of the row. This also holds for the two Textract steps below.

The harmful-content categories required by this AWS plugin do not include
Azure Content Safety's `self_harm` category. A deployment must not claim Azure
coverage parity unless an additional approved control covers that category.

When a control mode is `required`, these shields must cover every stream an
`llm` node emits — including its `on_error` path. See
[Required controls and error routing](#required-controls-and-error-routing) for
the two conforming shapes and what each does to a failed row.

### AWS Textract document analysis

`aws_textract_document_analysis` runs Amazon Textract's asynchronous
document-analysis job over a document already stored in S3, and adds the
extracted text, tables, forms, and layout to the row.

Documents are located in one of two mutually exclusive modes:

- **Static bucket mode**: `bucket` names the S3 bucket directly and rows carry
  only relative object keys in `key_field`. An optional `key_prefix` (a
  canonical relative path) is joined ahead of every row key, and row keys are
  rejected if they are absolute, contain traversal segments, or overflow the
  joined 1024-byte S3 key bound. This is the mode the Web Composer's operator
  document profiles lower into: rows carry keys, never locations.
- **Row-data mode**: `bucket_field` and `key_field` name the input fields
  holding the bucket and key, so one manifest row supplies both halves of the
  document location.

In both modes `version_field` is optional and pins a specific S3 object
version.

Because those references come from row data, the manifest source must
**guarantee** `doc_bucket`/`doc_key` as required declared fields.
`required_input_fields` is a graph-validated contract, and either `mode:
fixed` or `mode: flexible` satisfies it as long as the two fields are declared
required — fields marked optional with `?` are not guaranteed, since a
producer is allowed to omit them. Only a fully-dynamic `mode: observed`
producer fails: the graph fails to build with `Schema contract violation …
Producer (csv) guarantees: (none - dynamic schema)`. This complete example
runs as written:

```yaml
sources:
  manifest:
    plugin: csv
    on_success: extract_in
    options:
      path: /app/input/manifest.csv
      on_validation_failure: discard   # required on the csv source
      schema:
        mode: fixed                    # fixed or flexible both work here; proves doc_bucket/doc_key exist
        fields:
          - "doc_id: str"
          - "doc_bucket: str"
          - "doc_key: str"

sinks:
  extracted:
    plugin: json
    on_write_failure: discard
    options:
      path: /app/output/extracted.json
      schema:
        mode: observed

transforms:
  - name: extract_invoice
    plugin: aws_textract_document_analysis
    input: extract_in
    on_success: extracted
    on_error: discard
    options:
      region: ap-southeast-2
      bucket_field: doc_bucket
      key_field: doc_key
      feature_types: [TABLES, FORMS]
      text_field: document_text
      page_count_field: page_count
      required_input_fields: [doc_bucket, doc_key]
      schema:
        mode: observed
```

with a manifest of the shape:

```csv
doc_id,doc_bucket,doc_key
1,my-documents-bucket,invoices/2026-07/invoice-001.pdf
```

`feature_types` is a unique selection from `TABLES`, `FORMS`, `QUERIES`,
`SIGNATURES`, and `LAYOUT`.

**`QUERIES` and `queries` are bound together in both directions.** The
constraint is not one-way: `QUERIES` in `feature_types` without a `queries`
array is rejected, and a `queries` array without `QUERIES` in `feature_types`
is rejected too — both with `queries and the QUERIES feature must be configured
together`. Add or remove the pair as a unit.

Each `queries` element is a question put to every document:

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `text` | string | **Yes** | The question, 1–200 characters |
| `alias` | string | No | Short label for the answer, 1–200 characters |
| `pages` | list of strings | No | Page selectors; empty (the default) means Textract's own default page selection |

`text` and `alias` are restricted to the character set Amazon Textract accepts
for query text (ASCII letters, digits, whitespace, and common punctuation); a
value outside it is rejected at configuration time, not at call time.

Each `pages` selector is 1–9 characters matching `^[0-9*-]+$` and is one of a
single positive page number (`"3"`), a closed range (`"1-3"`, ordered, both
endpoints positive), an open-ended range (`"2-*"`), or `"*"` for every page.
`"*"` must be the only selector, and duplicate selectors are rejected.

```yaml
      feature_types: [TABLES, FORMS, QUERIES]
      queries:
        - text: What is the invoice total?
          alias: invoice_total
          pages: ["1"]
        - text: What is the payment due date?
          alias: due_date
          pages: ["1-3"]
        - text: Who is the vendor?          # pages omitted
```

Query answers arrive as the normalized `queries` facet. Land them on a row field
with `extract: {queries: <field_name>}`, or read them out of the bounded
aggregate in `result_field`.

Choose at least one output field or the extraction has nowhere to land:
`text_field` (page-ordered `LINE` text), `page_count_field`,
`metadata_field` (bounded job metadata), `result_field` (the bounded
provider-shaped aggregate), or `extract` (mappings from normalized document
facets to row fields).

**Credentials.** `auth_mode` defaults to `default_chain`, which uses the
ordinary AWS credential chain — on ECS, the task role. `secret_refs` mode
exists for CLI and batch pipelines that resolve credentials from ELSPETH secret
references; web-authored pipelines must not carry access keys.

**IAM.** The calling identity needs `textract:StartDocumentAnalysis` and
`textract:GetDocumentAnalysis`. Neither action names an ARN, so `"*"` is the
only expressible resource — the effective scope is the S3 object grant, because
Textract reads `DocumentLocation.S3Object` under the caller's own credentials
and can therefore only analyse documents the identity could already read. The
AWS ECS scenario module grants both actions to the task role and carries the
same statement in the permissions boundary.

**The S3 object must fall inside the caller's own object grant, and a document
outside it fails misleadingly.** The effective read scope is whatever
`s3:GetObject` grant the pipeline identity holds. When `version_field` is
configured, the identity also needs `s3:GetObjectVersion` on that same object
scope; `s3:GetObject` alone does not authorize the version-pinned read. In the
reference AWS ECS deployment both actions are granted on
`<bucket>/<namespace>/<run_id>/*`, so documents must live under that prefix — a
document elsewhere in the *same* bucket is unreadable. Textract reports that as
`{"code": "InvalidS3ObjectException", "error_type": "service_error", "reason":
"submit_failed"}`; the provider does not distinguish an authorization miss from
a missing or corrupt file. ELSPETH therefore classifies this code with
`cause: s3_object_unreadable` and an `error` hint in the audit reason: check
the role's `s3:GetObject` scope and, for a version-pinned row,
`s3:GetObjectVersion` (then object existence and region) before suspecting the
document itself. Read the granted prefix from the task-role policy rather than
guessing:

```sh
aws iam get-role-policy --role-name <task-role> --policy-name <task-policy> \
  --query 'PolicyDocument.Statement[?Sid==`UseAcceptanceObjects`].Resource' --output json
```

To tell an authorization problem from a bad document, submit the identical
object with a principal you know can read it
(`aws textract start-document-analysis --document-location ...`). If that
succeeds, the file is fine and the pipeline identity's object grant is the
problem.

**Bounds and polling.** Submission, each status poll, each further page and
each AWS retry use one request apiece from the document analysis rate limit.
Each document is capped by `max_result_pages`,
`max_blocks`, and `max_result_bytes`, and the job poll is governed by
`poll_interval_seconds`, `poll_backoff_multiplier`, `poll_max_interval_seconds`,
`poll_timeout_seconds`, and `batch_wait_timeout_seconds`. The defaults suit
ordinary business documents; raise the caps deliberately, because they bound
how much provider-shaped data can enter one row.

**Extracted text is untrusted third-party content.** A document supplied by an
outside party can carry text crafted to steer a downstream model, exactly like
a scraped web page. Put a prompt shield between this transform and any `llm`
node that consumes its output. When `ELSPETH_WEB__PLUGIN_CONTROL_MODES` sets
`prompt_shield` to `required`, web-authored pipelines cannot omit that shield;
under `recommend` it is the author's responsibility.

### AWS Textract inline analysis

`aws_textract_inline_analysis` is the synchronous sibling: each row names a
payload-store content hash (`blob_ref_field`, default `blob_ref` — the field
the `blob_rows` source emits), and the transform retrieves the bytes with
integrity checking, verifies the byte signature of the **required, explicit**
`document_format` (`jpeg`, `png`, or `pdf` — no `jpg` alias, runtime never
infers), and sends them as inline bytes to one audited `AnalyzeDocument` call.
Output projections (`text_field`, `page_count_field`, `metadata_field`,
`extract`, `result_field`) match the asynchronous plugin, so downstream nodes
can switch between S3 and blob ingestion unchanged.

```yaml
transforms:
  - name: analyze
    plugin: aws_textract_inline_analysis
    input: documents
    on_success: results
    on_error: failures
    options:
      region: ap-southeast-2
      auth_mode: default_chain
      document_format: png
      feature_types: [TABLES, FORMS]
      text_field: textract_text
      schema: {mode: observed}
```

**Bounds.** Documents are capped at 5 MiB (`max_document_bytes` may lower but
never raise that provider bound), PDF support is single-page only, and a
response proving any page count other than one fails the row. Queries are
limited to Textract's synchronous ceiling of 15, with page selectors
restricted to `["1"]` or `["*"]`. Larger, multipage, or already-S3 documents
belong in `aws_textract_document_analysis`.

**Billing.** Synchronous `AnalyzeDocument` has no idempotency token. Every
attempt, including AWS retries and engine retries, uses one request from
the inline analysis rate limit and may incur a charge. The per-row success
metadata records the SDK attempt count.

**IAM.** The calling identity needs `textract:AnalyzeDocument` (no ARN-scoped
resource exists). No S3 access is involved — the document bytes travel in the
request, and the call audit records their SHA-256 hash and length, never the
bytes.

The untrusted-content guidance above applies identically: inline-extracted
text taints downstream `llm` nodes, and the web surface counts this plugin
among untrusted-content producers.

### Required controls and error routing

When a control mode is `required`, the web surface checks each `llm` source or
transform separately. A required prompt shield stands directly before each
model transform. A required content-safety control stands directly after each
model source or transform. Before a model, gates, queues, row unions,
coalesces with `merge: union`, `passthrough`, `keyword_filter` and pass-through
checks may intervene
only when every arm is covered and no step adds fields or changes values. After
a model, only gates, queues, row unions and pass-through checks may intervene.
Every fork branch, gate route and queue input must satisfy the same rule.
Before a model, an intervening step's error route need not discard, because
that route does not reach the model. After a model, every intervening step
uses `on_error: discard`, except that a content-safety check may route its own
rejected rows separately. On a branch, a gate may also end failed rows at
the row union that closes the branch.

Inside a partial join, a required check may stay in one branch only when every
field it reads is a model answer written in that branch; otherwise use
`require_all` or, when the text exists before the split and isn't checked there
yet, put the check there. For a partial collector, move the model and its check before the step that
opens the group, or use `require_all`.

The prompt shield scans every declared model input. If the model has no
provably complete declaration, only `fields: all` covers it. The shield reads
the text immediately before the model receives it. Earlier steps may have
changed the text; those earlier values are not treated as scanned.

The content-safety control scans the raw response and every structured text
field the model says it writes. The control reads the text as the model wrote
it. Later steps may change it, and it is not scanned again. Consecutive
controls may divide the same field set when one control has a field-count
limit.

When one query depends on an earlier query's answer and a required check must
stand between them, use separate model steps with the check between them.

A step whose class declares a blocking content-protection capability is
refused when its `on_error` names an output that its own success route can
also reach. This holds in every control mode. Send rejected rows to a separate
output or discard them.

**With `content_safety: required`, an `llm` node's `on_error` may not name a
sink.** Two independent rules combine:

- A transform's `on_error` is a sink name, `discard` or, on a branch, the join
  that closes it — never a **connection name**. Naming a stream there fails
  graph construction with `No producer for connection '<name>'`, because only
  `on_success` publishes a connection. So no transform, including a control, can
  be interposed on an error path.
- Any sink target on that path fails the coverage check with
  `output_error_route_not_post_dominated`, because the row reaches a sink
  without passing the control.

`discard` therefore always conforms, and so does the join that closes the
node's own branch:

```yaml
transforms:
  - name: summarize_document
    plugin: llm
    input: summarize_in
    on_success: screen_summary_in
    on_error: discard                 # a sink here fails the check
    options:
      provider: bedrock
      model: bedrock/anthropic.claude-3-5-sonnet-20240620-v1:0
      region_name: ap-southeast-2
      prompt_template: "Summarise: {{ row.document_text }}"
      required_input_fields: [document_text]
      response_field: summary
      schema:
        mode: observed

  - name: screen_summary
    plugin: aws_bedrock_content_safety
    input: screen_summary_in
    on_success: output
    on_error: quarantine
    options:
      guardrail_identifier: operatorcontentguardrail
      guardrail_version: "4"
      region: ap-southeast-2
      fields: [summary]               # must cover the llm response_field
      source: OUTPUT
      schema:
        mode: observed
```

The success-path control must scan every text field the `llm` node writes. In
this example the only such field is `response_field: summary`, so it pairs with
`fields: [summary]`.

What `discard` costs you is the row's **content**, not the record of it. The
failed row reaches no sink, so there is nothing to inspect or re-drive later; the
audit trail still records the terminal outcome for that row and its content hash,
so the failure remains explainable, attributable to the node, and countable in
run accounting.

If a deployment genuinely needs failed LLM rows preserved in a quarantine sink,
that is an operator decision rather than an authoring workaround. `on_error:
<quarantine sink>` builds and runs perfectly well; it is only the *required*
control mode that rejects it. Either the operator sets `content_safety` to
`recommend` in `ELSPETH_WEB__PLUGIN_CONTROL_MODES` — making the control the
author's responsibility, as it is by default — or the pipeline runs under the
CLI/batch runtime, where the web plugin policy does not apply.

Prompt shields inspect text fields only; they do not read image bytes. An
`llm` transform with non-empty `image_inputs` therefore does not satisfy a required
prompt-shield control. Read the text out of the document first, check it with
the prompt shield, then give the text to the model.

On both sides, the control's field names are interpreted by that control's own
configuration contract. A model declaration and its adjacent shield resolve a
header spelling and the corresponding normalized row name to the same value;
no processing step is permitted between them.

---

## Gate Settings

Config-driven routing based on expressions. Gates evaluate conditions and route rows to sinks or forward them.

```yaml
gates:
  - name: quality_check
    input: enriched
    condition: "row['confidence'] >= 0.85"
    routes:
      "true": next_step_in   # Connection name for downstream node
      "false": discard       # Virtual terminal discard; records gate_discarded
    on_error: discard         # A failed decision counts as gate_error_discarded

  - name: amount_threshold
    input: validated
    condition: "row['amount'] > 1000"
    routes:
      "true": high_values
      "false": output
    on_error: gate_errors
```

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `name` | string | **Yes** | Unique gate identifier |
| `input` | string | **Yes** | Connection name to receive data from |
| `condition` | string | **Yes** | Expression to evaluate (see [Expression Syntax](#expression-syntax)) |
| `routes` | object | **Yes** | Maps evaluation results to destinations |
| `on_error` | string | **Yes** | Sink name, `discard` or the join that closes this branch for a row the gate cannot route |
| `fork_to` | list | No | Branch paths for fork operations |

### Route Destinations

| Destination | Behavior |
|-------------|----------|
| `<connection_name>` | Forward to a downstream node that declares this as its `input` |
| `<sink_name>` | Route directly to named sink |
| `fork` | Split to multiple paths (requires `fork_to`) |
| `discard` | Stop this branch without a sink; records an audited `gate_discarded` terminal outcome |

All route destinations must be explicit connection names, sink names, `fork`, or the virtual `discard` target. There is no implicit "forward to next step" — every routing decision must name its destination.

### Expression Evaluation Failures

Every gate requires `on_error`. ELSPETH refuses a missing choice, invalid
condition syntax, or forbidden expression constructs before the run starts.

Only the affected row goes to `on_error` if the condition fails (a missing
field, division by zero, or comparing text with a number) or returns no
matching route (an unknown category, null, or another unsupported value).
Other rows continue. If some rows succeed, the run ends
`completed_with_failures` (exit code 1).

- Prefer a named sink when the rows matter. It keeps the values the gate
  received. The audit records a failed gate state, a `DIVERT` event, and
  `(failure, on_error_routed)` with `sink_name` and `error_hash`.
- `on_error: discard` sends the row to no output. The audit keeps
  the reason and `(failure, gate_error_discarded)` with `error_hash`. There is
  no sink or routing event. A route **target** of `discard` is a successful
  decision recorded as `(success, gate_discarded)`.

A fault in ELSPETH itself, such as an unregistered edge or a failed audit
write, still ends the run.

### Boolean Conditions

Boolean expressions (comparisons, `and`/`or`) must use `"true"`/`"false"` as route labels:

```yaml
# CORRECT - boolean condition uses true/false
gates:
  - name: threshold
    input: raw_data
    condition: "row['amount'] > 1000"
    routes:
      "true": high_values
      "false": output
    on_error: discard

# WRONG - boolean condition with non-boolean labels
gates:
  - name: threshold
    input: raw_data
    condition: "row['amount'] > 1000"
    routes:
      "above": high_values  # ERROR: condition returns True/False, not "above"
      "below": output
    on_error: discard
```

### Fork Operations

A gate with `condition: "True"` copies every row without reading any fields.
It cannot fail on row data, so use `on_error: discard`.

Split rows to multiple parallel paths:

```yaml
gates:
  - name: parallel_analysis
    input: rows
    condition: "True"
    routes:
      "true": fork
      "false": fork
    fork_to:
      - sentiment_path
      - entity_path
    on_error: discard
```

---

## Aggregation Settings

Batch rows until a trigger fires, then process as a group.

```yaml
aggregations:
  - name: batch_stats
    plugin: batch_stats
    input: enriched
    on_success: output
    on_error: discard           # Sink for every row of a failed batch, or 'discard'
    trigger:
      count: 100              # Fire after 100 rows
      timeout_seconds: 3600   # Or after 1 hour
    output_mode: transform
    # Omit expected_output_count because group_by can emit multiple rows
    options:
      schema:
        mode: observed
      value_field: amount
      group_by: customer_tier  # Optional: one aggregate row per tier
      compute_mean: true
```

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `name` | string | **Yes** | Unique aggregation identifier |
| `plugin` | string | **Yes** | Aggregation plugin name |
| `input` | string | **Yes** | Connection name to receive data from |
| `on_success` | string | No | Where successful output rows go (sink name or connection name) |
| `on_error` | string | **Yes** | Where the rows of a FAILED batch go. A batch fails as a whole: when the batch transform returns an error, EVERY buffered row is written to this sink with its original values (each recorded `on_error_routed` with the batch reason), or with `discard` each row is recorded quarantined without being written. A plugin contract violation raised before the flush records anything (for example a buffered row that fails the aggregation's typed `schema`) fails the batch the same way; any other exception the batch transform raises still aborts the run. |
| `trigger` | object | No | When to flush the batch early; omit for end-of-source only |
| `output_mode` | string | No | `passthrough` or `transform` (default: `transform`) |
| `expected_output_count` | int | No | For `transform` mode: validate output row count |
| `options` | object | No | Plugin-specific configuration |

The `report_assemble` aggregation collates a batch of text rows into a single report row with pagination metadata sourced from the batch context:

```yaml
aggregations:
  - name: pages
    plugin: report_assemble
    input: lines
    on_success: output
    on_error: discard
    trigger:
      count: 80
    output_mode: transform
    expected_output_count: 1
    options:
      schema:
        mode: observed
      text_field: line
      format: markdown
      title: "Run report"
```

Omit `trigger` to emit a single report covering all source rows at end-of-source.

`report_assemble` is aggregation-only. Its pagination fields come from the
aggregation flush window, and a collector's end-of-group flush has no window, so
`elspeth validate` refuses it under `collectors:`. It also refuses any
batch-aware plugin under `transforms:`, because a batch plugin processes a list
of rows and cannot run one row at a time.

### Trigger Configuration

> **Not yet met in 0.8.22.** A second worker can change which rows go into a
> group, their order, or which branches reach a merge first. `elspeth join`
> refuses runs with a count trigger (including a condition that reads
> `batch_count`), an aggregation or collector fed by a split, one aggregation
> feeding another, or a merge that can finish without all branches.
> It also refuses runs where a split, a fork or a step after a split,
> fork or group sends ordinary rows to a local CSV output with an
> observed or flexible schema, even in append mode.
> To use several workers, declare all the output fields in a fixed schema.
> See [which runs can take another
> worker](../guides/user-manual.md#adding-a-worker). Let the running worker finish
> alone. If it has stopped, use `elspeth resume <run_id> --settings <settings_file>` to check how to continue.

Every trigger type is optional. Configure any combination for early flushes, or
omit `trigger` (or use `{}`) to flush only at end of source, which is always
checked:

| Trigger | Type | Description |
|---------|------|-------------|
| `count` | int | Fire after N rows accumulated |
| `timeout_seconds` | float | Fire after N seconds since first accept |
| `condition` | string | Fire when expression evaluates to true |

Multiple triggers can be combined (first to fire wins):

```yaml
trigger:
  count: 1000
  timeout_seconds: 3600
  condition: "row['batch_count'] >= 500 and row['batch_age_seconds'] < 30"
```

**Important:** Trigger conditions operate at the **batch level**, not the row level. Only `batch_count` and `batch_age_seconds` are available as row keys. For row-level routing decisions, use Gates instead.

**Note:** End-of-source is always checked implicitly and doesn't need configuration.

### Output Modes

| Mode | Behavior |
|------|----------|
| `transform` | Batch applies transform function to produce results (default) |
| `passthrough` | Each buffered row continues as its own token, carrying the row the plugin returned for it |

`passthrough` carries only a plugin whose flush emits exactly one row per
buffered row, in order (the plugin class declares
`flush_emits_one_row_per_buffered_row`). Two shipped batch plugins do:
`batch_rank`, which adds each row's rank and percentile within the batch and
emits every buffered row, an unranked one (null or non-finite value) included
([example](../../examples/batch_rank_passthrough/README.md)), and
`batch_duplicate_annotator`, which retains every member with complete-source
duplicate admission and cause annotations. The latter requires an omitted/empty
trigger; configured count, timeout and condition triggers are refused. Every other
shipped batch plugin reduces the batch (`batch_stats`, `report_assemble`, …),
replicates rows (`batch_replicate`) or skips rows (`batch_outlier_annotator`
skips a null or non-finite value), so `elspeth validate` and the composer
refuse it under `passthrough`, with "Use output_mode: transform".
A plugin that declares the capability and then returns another shape is a
plugin bug: every row of the batch is recorded failed and the run aborts
(exit 4).

For N→1 aggregation (e.g., computing statistics), use `transform` mode with `expected_output_count: 1` to validate cardinality.

---

## Coalesce Settings

Merge tokens from parallel fork paths back into a single token.

```yaml
coalesce:
  - name: merge_analysis
    branches:
      - sentiment_path
      - entity_path
    policy: require_all
    merge: union

  - name: quorum_merge
    branches:
      - fast_model
      - slow_model
      - fallback_model
    policy: quorum
    quorum_count: 2
    merge: nested
    timeout_seconds: 30
```

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `name` | string | **Yes** | Unique coalesce identifier |
| `branches` | list or dict | **Yes** | Branch names to wait for (min 2). List form `[a, b]` is shorthand for `{a: a, b: b}`. Dict form maps branch identity → input connection. |
| `on_success` | string | No | Sink name or connection name for coalesce output (required when coalesce is terminal) |
| `policy` | string | No | How to handle partial arrivals (default: `require_all`) |
| `merge` | string | No | How to combine data (default: `union`) |
| `union_collision_policy` | string | No | Field-level collision resolution for `merge: union` (default: `last_wins`) |
| `timeout_seconds` | float | No | Max wait time |
| `quorum_count` | int | No | Minimum branches required (for `quorum` policy) |
| `select_branch` | string | No | Which branch to take (for `select` merge) |

### Policies

| Policy | Behavior | Requirements |
|--------|----------|--------------|
| `require_all` | Wait for all branches | - |
| `quorum` | Wait for N branches | `quorum_count` required |
| `best_effort` | Wait until timeout, use what arrived | `timeout_seconds` required |
| `first` | Use first branch to arrive | - |

### Merge Strategies

| Strategy | Behavior | Requirements |
|----------|----------|--------------|
| `union` | Combine all fields from all branches | - |
| `nested` | Each branch's data nested under branch name | - |
| `select` | Take data from one specific branch | `select_branch` required |

### Union Collision Policy

When `merge: union` is used and two or more branches emit the same field name, `union_collision_policy` controls how the field-level conflict is resolved. This is **only meaningful for `merge: union`** — it is ignored for `nested` and `select`.

| Value | Behavior |
|-------|----------|
| `last_wins` *(default)* | The last branch in declaration order wins. Matches the historical behavior of union merges. |
| `first_wins` | The first branch in declaration order wins. |
| `fail` | Any field two arriving branches both carry fails that row's merge group: no merged row is produced, each consumed branch row is recorded `FAILED` with the closed reason `union_field_collision`, and field origins and contributing branch names are written to each failed node state. The run continues with the next row. A collision that is certain from config — every merge the arrival policy can perform sees two branches that both *guarantee* the same field (for example fields a `fixed` source forwards on every branch) — is refused at build, before any row is read. |

> **Note on `fail`:** Collision detection is **name-based**, not value-based. Two branches that both emit a field called `id` with the *same* value still trigger `fail` — the executor does not compare values to decide whether the overlap is "real." If your branches share trivially-identical fields (like an `id` carried unchanged through both transforms), use `last_wins` or `first_wins` instead, or rename the shared fields out of one branch.

Regardless of the chosen value, every union merge records:

- `union_field_origins` — a mapping from every merged field to the branch that produced the winning value. Always populated so auditors can reconstruct field-level provenance even when no collision occurred.
- `union_field_collisions` — a mapping from each colliding field to the ordered list of contributing branches. Populated only when at least one field collided.

Collision audit metadata deliberately does not contain raw values, value hashes, or
Python value types. This prevents low-entropy branch values from being recovered by
offline enumeration while preserving the branch, field, and winner provenance needed
to explain first-wins, last-wins, and failed merges.

`union_collision_policy` is **orthogonal to `policy`**: `policy` governs branch-level arrival (what to do when some branches never arrive), while `union_collision_policy` governs field-level conflict within an already-assembled merge. They are independent axes and can be combined freely.

```yaml
coalesce:
  - name: strict_merge
    branches:
      - sentiment_path
      - entity_path
    policy: require_all          # branch-level arrival policy
    merge: union
    union_collision_policy: fail  # field-level collision policy — fail the row's group on overlap
    on_success: output
```

---

## Pipeline Dependencies

Declare pipelines that must run before this one. Used for multi-pipeline workflows like RAG ingestion (index first, then query).

```yaml
depends_on:
  - name: indexing
    settings: pipelines/index_pipeline.yaml
```

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `name` | string | **Yes** | Unique label for this dependency |
| `settings` | string | **Yes** | Path to the dependency pipeline settings file |

Dependencies are executed in order before the main pipeline starts. The main pipeline starts only if each one ended `completed`. Each dependency produces a `DependencyRunResult` recorded in the audit trail.

---

## Commencement Gates

Go/no-go conditions evaluated after dependencies complete but before the main pipeline starts. Use these for pre-flight checks (e.g., confirming a dependency run completed).

```yaml
commencement_gates:
  - name: indexing_done
    condition: "dependency_runs.get('indexing') is not None"
```

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `name` | string | **Yes** | Unique label for this gate |
| `condition` | string | **Yes** | Expression evaluated against pre-flight context (see the bound names below) |

Conditions use the same restricted grammar as gates and aggregation triggers
(see [Expression Syntax](#expression-syntax)), but they run before any row
exists, so `row` is **not** bound. Exactly three names are available:

| Name | Shape | Description |
|------|-------|-------------|
| `collections` | `{<collection>: {reachable, count}}` | One entry per [collection probe](#collection-probes); always empty since 0.8.18, which ships no probe provider |
| `dependency_runs` | `{<name>: {run_id, settings_hash, duration_ms, indexed_at}}` | One entry per completed [pipeline dependency](#pipeline-dependencies) |
| `env` | `{<key>: <value>}` | Explicitly supplied non-secret gate environment values |

Because attribute access is forbidden by the grammar, every lookup is a
subscript or a single-argument `.get()`:
`dependency_runs['indexing']['run_id']`, not `dependency_runs['indexing'].run_id`.

Gate failures raise `CommencementGateFailedError` and abort the pipeline. Gate
passes are recorded in the audit trail; the audited context snapshot includes
`collections` and `dependency_runs` in full but records only the *key names*
from `env`, never its values.

---

## Collection Probes

No collection probe provider ships since 0.8.18. The only provider probed
Chroma collections and was removed with the chromadb dependency. The
`collection_probes` field remains, but it must be empty or absent: a non-empty
list is refused when settings load with

```text
collection_probes is not supported: no collection probe provider ships since 0.8.18 (the Chroma provider was removed with the chromadb dependency). Remove collection_probes from settings.
```

Because nothing is probed, `collections` in a commencement gate is always an
empty mapping, and a condition that subscripts it fails the gate with
`CommencementGateFailedError`. Remove gate conditions that read `collections`
along with the probes.

---

## Landscape Settings (Audit Trail)

Configure the audit trail database and optional change journal.

```yaml
landscape:
  enabled: true
  backend: sqlite
  url: sqlite:///./runs/audit.db
  export:
    enabled: true
    sink: audit_archive
    format: json
    signing_mode: hmac_sha256
    authentication_policy: required
    compartment_id: production
    signer_key_id: audit-export-2026-q3-v1
    signing_secret_ref: ELSPETH_AUDIT_EXPORT_SIGNING_KEY
    signer_rotation_policy: multi_version
    total_record_limit: 1000000
    total_byte_limit: 1073741824
    chunk_limit: 100
    per_chunk_record_limit: 10000
    per_chunk_byte_limit: 16777216
    spool_root: .elspeth/audit-export-spool/primary
    content_store:
      content_store_id: audit-archive-v1
      namespace: audit-exports
      root: .elspeth/audit-export-content-store/primary
      policy_version: retention-v1
      retention_days: 2555
      durability: replicated
  # Optional: JSONL change journal for emergency backup
  dump_to_jsonl: false
  dump_to_jsonl_path: audit.journal.jsonl
  dump_to_jsonl_include_payloads: false
```

For file-backed SQLite, ELSPETH resolves a relative journal path against the
database directory and requires the resolved path to stay inside it. Here,
both files live under `./runs/`. See [JSONL Change Journal](#jsonl-change-journal)
for worker paths and startup recovery.

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `enabled` | bool | `true` | Audit recording is mandatory. `false` is refused |
| `backend` | string | `sqlite` | Database backend: `sqlite`, `sqlcipher`, `postgresql` |
| `encryption_key_env` | string | `ELSPETH_AUDIT_KEY` | Environment variable holding the SQLCipher passphrase (`backend: sqlcipher` only) |
| `url` | string | `sqlite:///./data/audit.db` | [Database URL](#database-urls) matching the selected backend |
| `export` | object | (disabled) | Post-run audit export configuration |
| `dump_to_jsonl` | bool | `false` | Write append-only JSONL change journal |
| `dump_to_jsonl_path` | string | Derived for SQLite | JSONL destination required for PostgreSQL when journaling is enabled |
| `dump_to_jsonl_fail_on_error` | bool | `false` | Propagate publication and acknowledgement I/O errors during startup recovery |
| `dump_to_jsonl_include_payloads` | bool | `false` | Include request/response bodies in journal |
| `dump_to_jsonl_payload_base_path` | string | (from payload_store) | Payload store path for inlining |

### Database URLs

Use one of these lowercase SQLAlchemy prefixes for Landscape, Web sessions
and `database` sinks. The deployment may require a specific backend.

| Database | Accepted prefixes |
|---|---|
| SQLite | `sqlite://`, `sqlite+pysqlite://` |
| PostgreSQL | `postgresql://`, `postgresql+psycopg2://`, `postgresql+psycopg://` |

The `postgres` extra supplies both PostgreSQL drivers. Web runs require
PostgreSQL for `database` sinks. Keep passwords out of SQLite URLs.
An `unsupported_driver` error means the prefix must match an entry in the
table. For `bad_port`, check that the port is a number.

- **SQLite stores.** For a writable unencrypted Landscape file or a Web
  session file, use a plain path such as `sqlite:///./data/audit.db`.
  Omit all query options, including `timeout`. A `file:` URI or a symlink
  as the target is refused. Give each store its own file.
- **SQLCipher.** Set `backend: sqlcipher`, use a plain SQLite file path and
  supply the passphrase through `encryption_key_env`. Local Web startup
  requires a query-free Landscape URL even for an encrypted file.
- **CLI SQLite sinks.** `sqlite:///out.db?timeout=3` sets a connection
  option. It also works with `uri=true`. ELSPETH refuses URI parameters
  that would become part of a plain filename. To apply them, use a
  `file:` path with `uri=true`, such as
  `sqlite:///file:out.db?uri=true&cache=shared`.

While a run uses a PostgreSQL audit database, its sessions have the
`application_name` `elspeth:<run id>:<process>`. The last part is eight
hexadecimal digits that differ between the processes of a run, for example
between `elspeth run` and an `elspeth join`. A run ID longer than 46
characters, or with characters other than letters, digits, `.`, `_` and `-`,
is given by its beginning and a short digest. The name replaces an
`application_name` in the URL. Find the sessions of a run with
`SELECT * FROM pg_stat_activity WHERE application_name LIKE 'elspeth:<run id>:%'`.
ELSPETH uses the name to say that a run waits for a lock, and to end the wait
of a run that you stop. It looks for such waits over one connection of its
own, beside those that the run uses. Behind a connection proxy that does not pass the name
on, nothing is said of such a wait, and a second Ctrl-C takes effect only when
the lock is released.

Audit records derive the URL from the driver's connection arguments. They
omit passwords and retain only public parameters. PostgreSQL uses libpq's
public connection keywords. SQLite records URI parameters such as `mode`
and `cache` only when it opens a `file:` URI with URI processing enabled.
When SQLCipher constructs such a URI, the recorded URL includes it.

Keep the original table name in sink settings. In artifact locations,
`sales` uses `db://sales@sqlite:///out.db` and `sales@2026` uses
`db+quoted://sales%402026@sqlite:///out.db`. Decode the table component
once for `db+quoted://`. The artifact metadata retains the original name.

### Landscape schema epoch 60

Epoch 60 records which reading of a source produced each row
(`rows.source_read_ordinal`). It records each refused record's position
among refusals from that source (`validation_errors.source_error_ordinal`).
Both counts start at zero. The stored text of an accepted row keeps its
field order and number forms such as `5.0` and `-0.0`.

Epoch 59 records call effects and settlement times in `calls`. An admitted
request has status `sent` until a `success` or `error` sets `settled_at`.
Work item insertion order is recorded in `token_work_items.creation_seq`.
Workers use it to claim eligible siblings at the same step in emission order,
including after a retry. See [scheduler ordering](../architecture/adr/026-durable-token-scheduler.md#identity-and-ordering)
for the effect of concurrent workers on count windows.

Epoch 59 records declared secret accesses in `secret_resolutions`. A row is
inserted with `outcome = 'pending'` and settled once as `success` or `failure`.
Web commits the pending row before access. A command-line process retains
value-free access metadata and commits its completed rows together when its
ordinary Landscape lifecycle opens the store. An access made before run
creation carries its occurrence identity and can be linked to the run later.
A pending row has no terminal meaning.

Epoch 57 records each run's payload mode and, for runs with a payload
store, its namespace and inputs. The [payload ledger](../architecture/landscape.md)
records file use and refusals. For Web, provision a fresh Sessions store
at epoch 90 alongside Landscape epoch 60 and the new payload folder. The Sessions
store records the current pipeline version separately from history and records
credential findings with detector version 4.

Epoch 56 adds the state `cut_short` to `run_sources.lifecycle_state`, for a
source that was [not read to its end](#when-a-source-is-not-read-to-its-end),
and the column `run_sources.cut_short_error_id`, which names the validation
error that says why.
It replaces `loaded`, which no run recorded.

Epoch 55 added `node_states.claim_first_attempt`.

Epoch 54 records the decision that routed a failed row to a sink. The
scheduler stores the decision kind, reference and, for a transform error,
the state ID of the attempt in `token_work_items`. Recovery checks this
evidence before it retries delivery. Earlier stores lack these references.
Waiting work items are indexed in claim order and held rows in intake order.
Groups without members and losses that no leader has replayed have an index. A
store without these indexes is refused; start with a fresh store.

Epoch 53 introduced the payload ledger. A Landscape database and its payload
store form a pair. For a fresh installation choose an empty payload
directory, including when the previous installation used the default
`.elspeth/payloads`. A populated directory without a matching store
identity cannot be reused.

The [rate limit policy](#rate-limit-settings) introduced in epoch 52 remains
in `runs.rate_limit_policy_json`, separate from `settings_json` and `config_hash`.
This required field captures the policy in force at run start, including for
Web runs where the operator supplies it. The policy records `enabled`, the
default rate and wait cap, `persistence_enabled` and configured services.
The flag describes CLI file sharing. Web stores counts in Sessions and leaves
the flag off. The policy omits the path. Each service records the resolved rate and
cap, with `requests_per_minute_source` and `limiter_wait_seconds_source` set
independently to `entry` or `default`. Unlisted services use the defaults.

`calls.limiter_wait_ms` measures time spent acquiring capacity.
`calls.latency_ms` measures provider time and excludes that wait. In either
field, zero is a measurement and null means no measurement. A call refused
before dispatch has no provider latency. A call with rate limiting disabled
has no measured wait. Replay uses archived timings without acquiring
capacity. Verify records fresh timings for live calls.

This release refuses earlier Landscape stores.
Preserve each database, its payload store and its compatible application.
Provision an explicitly new, object-free target for a fresh installation.
There is no in-place upgrade.
Do not delete, recreate, restamp or downgrade an existing store, or roll an
older application back over an epoch-60 store. PostgreSQL schema-owner and
runtime/DML roles remain separate.

#### Earlier Landscape schema epochs (26 to 51)

Epoch 51 added `run_prompt_inputs`. When a Web run starts, in the same
transaction that creates its `runs` row and before any provider call, it
records each approved prompt file the run admitted (each row references its
run through a foreign key to `runs`): the node and option path,
the session file's blob ID, the SHA-256 of the bytes the run read, the review
anchor and the effective artifact hash. The run reads each file once and is
admitted only when those bytes equal the approved review snapshot. Sessions
epoch 79 introduced the corresponding prompt review snapshots and approval
evidence.

Landscape epoch 26 added durable sink-effect streams, effects, ordered members,
attempts, and sealed audit-export snapshots. Epoch 27 adds durable coalesce
effects and normalized parent evidence so materialization and completion can be
replayed safely after a crash. Epoch 28 moves primary-effect provenance onto
each failsink effect member so recovered batches spanning more than one primary
effect remain exactly attributable. Epoch 29 adds run-scoped token ancestry and
validation-error links, canonical node output-contract hashes, durable batch
expansion claims, and a transaction-owned sidecar-journal outbox. Each outbox
batch records its
canonical sidecar owner so another worker or path cannot publish or acknowledge
it. Epoch 30 adds `token_work_items.row_union_name` so a recovered scheduler can
attribute a blocked work item to its declared row_union barrier. Epoch 31
closes `token_work_items.status` over the public scheduler status enum so a
removed state such as `waiting` cannot be reintroduced through direct SQL.
Epoch 32 adds normalized, content-addressed aggregation result receipts. For
every successful transform or passthrough flush, node completion, batch
completion, the exact ordered outputs, and every member action commit in one
transaction. Resume can create a pending transform expansion, continue
passthrough rows with their original token identities, or finish an empty
result without invoking the aggregation plugin again. Empty-result member
outcomes commit with the scheduler barrier transition rather than in a separate
write. Epoch 33 gives token outcomes a composite (run_id, token_id) access
path so a run-scoped per-token read resolves through one index instead of
choosing between two single-column candidates. Epoch 34 adds the
unified-lineage groundwork tables (`token_lineage_frames`, `group_records`,
`group_losses`) and `token_work_items.lineage_path_json`. Epoch 35 flips
lineage onto that groundwork: the tri-column `fork_group_id`/`expand_group_id`/
`branch_name` discriminators are retired from `tokens`, `token_outcomes`, and
`token_work_items` (plus `token_outcomes.expected_branches_json`), and
`token_lineage_frames`/`lineage_path_json` become the sole lineage truth.
`join_group_id` stays — it is a merge-event identity, not a lineage-path
field. Epoch 36 binds every coalesce effect to its required non-null lineage
group so aggregation recovery cannot lose group identity. Epoch 37 widens the
auth provider discriminator on `auth_events` and `run_attributions` from three
values to five, admitting `vanguard` and `google` alongside `local`, `oidc`
and `entra`; the constraint only widens, but Landscape compares declared CHECK
text against the reflected constraint structurally, so it is a schema change
like any other and is cut over in the same service-stop window as sessions
epoch 50. Epoch 38 gives `scheduler_events` an auto-incrementing `seq` primary
key that is the authoritative replay order, and every reader orders by it;
`event_id` becomes a non-unique content digest of the transition that no
longer covers `recorded_at`. Events are stamped from database time, which is
whole-second on SQLite and one shared transaction timestamp on PostgreSQL, so
`(recorded_at, event_id)` tied and replayed in hash order, and two identical
transitions of one work item inside one second collided on the old primary
key. Epoch 39 adds immutable web run-start permit binding and recoverable
pre-effect admission state. Epoch 40 adds nullable call token measures and
quota-policy/secret-wiring admission evidence in the same prepared window as
Sessions epoch 55. Epoch 41 replaces the fallback-template digest with the
approved prompt artifact anchor, paired with session epoch 57. Epoch 42 requires
admission evidence v2 with token quota usage and limits; its decoder rejects
stored v1 evidence, so the store is refused even with an unchanged table layout.
Epoch 43 gives every digest column a shape CHECK, paired with session epoch 63;
SQLite ignores a declared `VARCHAR` width, so the width alone admitted any text.
Epoch 44 records run mode and source-run lineage, links replayed calls to their
source calls, stores verification decisions, and assigns fenced occurrence
indices to operations created under the run leader. See the
[sink-effect recovery runbook](../runbooks/sink-effect-recovery.md).
Epoch 45 adds an immutable collector-group failure verdict per group so the
run result can count structural failures independently of failed rows. The
verdict's `failure_reason` is the closed `CollectorGroupFailureReason`
vocabulary under a CHECK (`ck_collector_group_failures_failure_reason`), and
each failed member's hold names its `group_id`. A Landscape store created by
an earlier 0.8.1 pre-release build lacks that CHECK and is refused at startup
even though it reports epoch 46. It stays unchanged; use a new database.
Epoch 46 stores each valid source row's exact contract in `rows.source_contract_json`.
Replay and verify use that row-level evidence when sparse sources add fields
after the first row; older Landscape stores are refused and stay unchanged.
Epoch 47 gives verification exports an index ordered by run, recorded time,
and call ID, and indexes node states by run for corrupt verdict ownership
checks. Populated epoch-46 stores are refused and stay unchanged.
Epoch 48 writes a durable PENDING_SINK work item for every source-quarantined
row in the transaction that records it, so resume re-drives quarantined rows
like every other sink-bound token and never re-derives a source row. The
`run_coordination_events.event_type` CHECK admits `resume_refused`, the
value-free record of a resume refused because an undecided token has no
covering scheduler work. Epoch-47 stores are refused and stay unchanged.
Epoch 49 admits `pending_identities_purged` to the closed authentication audit
event vocabulary. The explicit administrator purge records the configured
retention window and the exact identities deleted in each bounded batch.
That historical boundary required a new schema.
Epoch 50 adds durable provider-attempt identity to run-call evidence so quota
settlement can recover without an in-memory attempt/call mapping. It also retains
nullable `calls.returned_model` independently of response payload retention.
Exported row-call and operation-call records include an additive nullable
`returned_model` field; consumers enforcing a closed export shape must admit it.

Data-preserving, version-to-version schema migrations become a first-class
compatibility obligation at 1.0. They are intentionally not a pre-1.0 promise.

#### Historical epoch-25 artifact identity

Landscape epoch 25 makes artifact logical-effect identity structural. Fresh
SQLite and PostgreSQL schemas carry a partial unique index on
`artifacts(run_id, idempotency_key)` for rows whose idempotency key is non-null.

An older SQLite or PostgreSQL Landscape schema missing this index is stale. Keep
that store unchanged and use a new database, as described above. Read-only and inspection-only
opens never alter schema. Code that only understands epoch 23 or 24 must not be
rolled back over an epoch-25-or-newer database.

#### Historical epoch-24 token ownership

Landscape epoch 24 makes the persisted row authoritative for token run
ownership. Fresh SQLite and PostgreSQL schemas enforce
`tokens(row_id, run_id) -> rows(row_id, run_id)` in addition to the existing
single-column references.

An older SQLite or PostgreSQL Landscape schema missing this constraint is stale.
Keep that store unchanged and use a new database, as described above. Code that only
understands epoch 23 must not be rolled back over an epoch-24-or-newer
database.

#### Historical epoch-23 boundary

Landscape epoch 23 adds `run_web_plugin_policy`, an optional one-to-one audit
row for each web-initiated run. The row records the immutable policy and
request-snapshot hashes, authorized and available kind-qualified plugin IDs,
control modes, selected implementations, safe profile aliases, plugin code
identities, the binding-generation fingerprint, and bounded decision codes.
It never records a principal ID, secret or secret-reference value, private
profile binding, or remote response payload. CLI runs correctly have no row.

Epoch 23 is a deliberate pre-1.0 one-way compatibility boundary for SQLite
and PostgreSQL. ELSPETH does not add this table to an existing pre-23
Landscape database. Keep that database unchanged. The database owner provides a
new one and runs the fresh schema-owner initialization path on it. Runtime/DML
roles must not receive DDL. Opening an epoch-23 store with epoch-22 code is unsafe;
deployment and rollback decisions must cite an approved release/schema
compatibility record rather than relying on a structural probe alone.

### Export Settings

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `enabled` | bool | `false` | Enable audit trail export after a run that ends `completed`, `completed_with_failures` or `empty`. A `failed` run is not exported, because it can still be resumed. **Not yet met in 0.8.22:** A run that fails first and ends well after `elspeth resume` is exported too. Until then, make that export with `elspeth export-resume <run-id> --execute` |
| `sink` | string | - | Sink name to export to (required when enabled) |
| `format` | string | `csv` | Export format: `csv`, `json` |
| `signing_mode` | string | required when enabled | `unsigned` or `hmac_sha256`; disabled export settings retain the `unsigned` model default, while every enabled export must state the decision |
| `authentication_policy` | string | `optional` | `required` refuses an unsigned export at configuration parsing; `optional` permits an explicitly unsigned export |
| `signer_key_id` | string | `UNSIGNED` | Credential-free public signer key ID/version recorded in snapshot identity |
| `signing_secret_ref` | string | - | Exact environment-variable name containing the HMAC key; required for `hmac_sha256` |
| `signer_rotation_policy` | string | `multi_version` | `multi_version` allows a new signer identity for a new snapshot; `single_export` refuses a different signer identity for the same export lineage |
| `exporter_version` | string | `landscape-exporter-auth-v2` | The only supported closed export format |
| `compartment_id` | string | required when enabled | Deployment marking matching `[a-z0-9][a-z0-9-]{0,62}`, required for every enabled export, signed or unsigned, including resume. Web execution uses the operator's `WebSettings.compartment_id`, overriding pipeline-authored values; CLI export settings must supply it explicitly |
| `serialization_version` | string | `audit-export-v5` | Only supported serialization for audit records |
| `chunking_algorithm_version` | string | `record-framing-v1` | Chunk-boundary algorithm identity |
| `include_raw_error_rows` | bool | `false` | Include bounded raw error rows when policy permits |
| `total_record_limit` | int | required when enabled | Maximum records derived for one snapshot |
| `total_byte_limit` | int | required when enabled | Maximum serialized bytes derived for one snapshot |
| `chunk_limit` | int | required when enabled | Maximum immutable chunks in one snapshot |
| `per_chunk_record_limit` | int | required when enabled | Maximum records in one chunk |
| `per_chunk_byte_limit` | int | required when enabled | Maximum serialized bytes in one chunk |
| `spool_root` | path | required when enabled | Private path below `.elspeth/audit-export-spool`; absolute and parent-traversal paths are refused |
| `content_store` | object | required when enabled | Explicit durable immutable-content policy |
| `content_store.content_store_id` | string | required | Credential-free store identity persisted with snapshots |
| `content_store.namespace` | string | required | Credential-free content namespace |
| `content_store.root` | path | required | Private local content root below `.elspeth/audit-export-content-store` |
| `content_store.policy_version` | string | required | Retention/durability policy version |
| `content_store.retention_days` | int | required | Retention period |
| `content_store.durability` | string | required | `fsync` or `replicated` |

In `audit-export-v5`, a row carries `source_read_ordinal` and a refused
record carries `source_error_ordinal`. An operation's `occurrence_index`
gives its position among operations of the same kind at that node, starting
at zero. A sink write recorded by a sink effect has a null position.
Its `sink_effect_id` identifies the write.

The run record includes `run_mode` (`live`, `replay` or
`verify`), `replay_from_run_id` (null for live runs) and the decoded
`rate_limit_policy` object. Operation and state calls include `source_call_id`
when linked to a source call and null otherwise. CSV uses empty cells for nulls.
Record signatures cover these fields. Both kinds of call contain nullable `latency_ms`
and `limiter_wait_ms` fields. Their meanings match the [Landscape
columns](#landscape-schema-epoch-60). The `sink_effect_stream` record has no
`role` field. The `sink_effect` and `sink_effect_member` records have it. These
differences change record hashes.
Use the earlier application to finish pending exports and verify archived
bundles. For new runs, remove an explicit `landscape.export.serialization_version`
or set it to `audit-export-v5`.

Auth-v2 binds `compartment_id` into the `audit_export_config.public_config` record and its public configuration hash for every export. With `signing_mode: hmac_sha256`, the marking is also covered by the signed manifest and record signatures. `landscape-exporter-auth-v1` is not accepted for new exports, verification, or resume. The cryptographic derivation algorithm label remains `audit-export-derivation-v1`; it is a separate version domain.

Enabled export is deliberately all-explicit: `signing_mode` must be present,
total capacity must fit within `chunk_limit × per_chunk_*_limit`, and the spool
must already be a private directory. Set `authentication_policy: required` in
deployments where an unsigned export must fail closed before a run starts.
Content-store retention never authorizes deletion of referenced snapshot
objects.

**Signing and rotation:** `signer_key_id` is a public, credential-free identity
that includes the operator's key version. It participates in snapshot identity,
so rotating a key means selecting a new key ID and secret reference together.
For auth-v2 snapshots that use the current serialization, `multi_version`
allows verification with each snapshot's recorded signer ID.
`single_export` refuses an identity change within that export lineage.
The value of `signing_secret_ref` is only the environment variable name. Key
bytes, secret values, hashes of weak key material, and low-entropy key-derived identifiers
are never persisted. See [Environment
Variables](environment-variables.md) for secret provisioning.

### Verify a delivered audit export

`elspeth audit-export verify` is the supported database-independent verifier
for delivered JSON and CSV exports. It rederives the canonical manifest,
record chain, chunk boundaries, snapshot identity, content hashes and HMAC
authentication. A CSV delivery is a directory containing
`audit_records.v5.jsonl`, `audit_manifest.v2.json`, and one deterministic CSV
projection per record type; verification authenticates the portable record
stream and then checks every delivered CSV byte and the exact file set against
that stream.

The verifier opens each delivered regular file once with no-follow,
nonblocking semantics, copies it through verifier-owned byte limits into
private temporary storage, and checks source descriptor and path identity
during that capture. Parsing, graph derivation, signature checks, and CSV
projection comparison use only those captured bytes. A successful result
includes `artifact_digest`: for JSON this is the SHA-256 of the exact captured
file; for CSV it is the canonical directory-bundle hash binding the sorted
relative names, content hashes, sizes, and bundle schema.

Success authenticates that private snapshot. It does not freeze, lock, or
certify the source pathname after capture. A downstream process that later
reads the source must keep it under stable custody or run verification again
and require the same `artifact_digest` immediately before use.

Verification requires authentication by default. Map every retained public
signer ID to the environment variable containing its historical HMAC key:

```bash
elspeth audit-export verify ./exports/run-123.jsonl \
  --key-ref audit-export-2026-q2-v1=ELSPETH_AUDIT_EXPORT_2026_Q2_KEY \
  --key-ref audit-export-2026-q3-v1=ELSPETH_AUDIT_EXPORT_2026_Q3_KEY

elspeth audit-export verify ./exports/run-123-csv \
  --key-ref audit-export-2026-q3-v1=ELSPETH_AUDIT_EXPORT_2026_Q3_KEY \
  --json
```

The verifier reads the signer ID from the authenticated export and resolves
that exact mapping. It has no current-key fallback. Keep each signer mapping
and key available for at least as long as exports signed by it are retained;
duplicate mappings and unknown signer IDs fail closed. Key bytes are read from
the named environment variables and never accepted on the command line.

For a deliberately unsigned legacy or development export, an operator must opt
into an integrity-only result:

```bash
elspeth audit-export verify ./exports/unsigned.jsonl --allow-unsigned
```

The result says `authenticated: false`. HMAC proves possession of a shared
secret; it does not provide public-key non-repudiation. Success exits 0,
verification or input failure exits 1 with a stable result code, and command
usage errors exit 2.

### Sink-effect resource and transport bounds

Effect adapters apply bounds before external publication. The relevant
settings and code-owned defaults are:

| Scope | Limit or setting | Current contract |
|---|---|---|
| Local file staging | bytes / rows | No fixed byte limit. Each prepared effect can contain up to 10,000,000 rows. Storage quotas still apply. |
| Local file target lock | lock wait | The run waits while it holds authority and a valid lease. It logs a warning after 5 seconds and every minute thereafter. After a stop request it waits up to 5 more seconds to write finished rows. A second Ctrl-C ends the wait immediately. |
| S3 object | `max_object_bytes`, `max_record_chars` | Defaults: 256 MiB and 1,000,000 characters; hard maxima: 1 GiB and 8,000,000 characters |
| Azure Blob object | `max_blob_bytes` | Default: 256 MiB; hard maximum: 1 GiB |
| Effect ownership | lease TTL | Coordinator default: 5 minutes; takeover is allowed only after expiry and increments the generation |
| Provider network | connect/read/request timeout | Must be bounded in the deployed provider client/SDK policy. These are not universal pipeline YAML fields; a transport failure becomes response-lost evidence and requires reconciliation, never assumed absence. |

Do not extend a network timeout beyond the operational lease window without a
coordinated lease/heartbeat policy. Do not raise staging or object limits by
bypassing validation: split the workload or change the reviewed adapter
contract.

### Remote effect body spool

S3 and Azure Blob effects stage their serialized bodies in a filesystem spool
before the conditional publish. The location is `ELSPETH_EFFECT_SPOOL_DIR`
when set, otherwise the project-local `.elspeth/sink-effect-spool/` (resolved
against the working directory, like the audit-export spool). Place the spool
on storage as durable as the landscape database — prepared plans reference
their staged bodies across process restarts. A body lost anyway (reboot,
tmp-cleaner) is re-derived from durable member payloads at commit time and
verified against the plan's sealed hash; a divergent re-derivation fails
closed. Do not repoint the spool while effects are in flight: plans seal their
stage path and a moved spool fails closed until the location is restored.

### JSONL Change Journal

The CLI can append a plaintext stream of changes alongside Landscape, even
when SQLCipher encrypts the database. Landscape remains the canonical audit
record. Protect the stream and its backups, especially if you include request
and response bodies.

```yaml
landscape:
  enabled: true
  url: sqlite:///./runs/audit.db

  # Enable the change journal
  dump_to_jsonl: true
  dump_to_jsonl_path: audit.journal.jsonl

  # Include LLM/HTTP request and response bodies
  dump_to_jsonl_include_payloads: true

  # Use strict startup recovery
  dump_to_jsonl_fail_on_error: true
```

Without an explicit path, SQLite uses `audit.journal.jsonl` for the example
database and `audit.journal.<worker_hex>.jsonl` for followers. An explicit
path overrides the worker suffix. For PostgreSQL supply a path, preferably
absolute, as a relative path resolves from the writer's working directory.
Each destination's `journal_owner` is the SHA-256 hex digest of the UTF-8
encoding of `os.path.normcase(str(Path(path).resolve()))`. Record the actual
paths. Changing destinations leaves the original backlog with its owner.
Reopen with the original path to drain it. Landscape serializes concurrent
drains for the same owner across processes.

The `--execute` forms of `resume`, `export-resume`
and `abandon` honor these settings. Their previews leave the journal untouched.
For a recovery command with a SQLite `--database` override, relative journal
paths resolve from the selected database directory. ELSPETH refuses execution
if different databases would use the same journal. This can happen even with
default paths, for example when `run.db` and `run.sqlite` sit in one directory.
Use settings that identify the intended database and its original journal.

Each journalled transaction commits a batch to `sidecar_journal_outbox`
before publication. Each JSON line carries `journal_batch_id`,
`journal_batch_ordinal` and `journal_batch_size`. The publisher syncs and
reads back the bytes before recording byte offsets and a digest in
`sidecar_journal_receipts` and removing the pending row in one transaction.

On a journal-enabled writer open, recovery checks the latest receipt for
that destination, even with an empty outbox. It verifies that byte range
only. A missing receipted file, changed checkpoint bytes or unexpected
trailing data raises an integrity error in either mode. Pending work is
processed in pages. If the file ends with an exact prefix of the pending
page, recovery appends just the missing bytes. A complete page still gets
synced and checked before acknowledgement. With no receipt, the file may
be absent. For a first pending page, recovery allows up to 4096 leading
CR/LF bytes.

With `dump_to_jsonl_fail_on_error: true`, a publication or acknowledgement
`OSError` during startup stops the open. The default logs deferred publication
or uncertain acknowledgement and can allow startup to continue. A live
delivery failure after commit cannot undo that commit, even in strict mode.
Check the owner's pending rows and receipts before retrying work. Follow
[CLI change journal backup and restore](../runbooks/backup-and-recovery.md#cli-change-journal-backup-and-restore)
for full-file verification and recovery.

### PostgreSQL Example

```yaml
landscape:
  backend: postgresql
  url: postgresql://user@host:5432/elspeth
```

**Note:** Passwords in URLs are fingerprinted (not stored) when `ELSPETH_FINGERPRINT_KEY` is set.

---

## Concurrency Settings

Configure parallel processing.

```yaml
concurrency:
  max_workers: 16
```

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `max_workers` | int | `4` | Maximum parallel workers |

**Recommendation:** Development: 4, Production: 16

---

## Rate Limit Settings

Limit external API calls to avoid throttling. Rate limits are applied at the **service level** - all plugins using the same service share the rate limit bucket.

```yaml
rate_limit:
  enabled: true
  default_requests_per_minute: 120
  default_limiter_wait_seconds: 30
  persistence_path: ./rate_limits.db
  services:
    azure_openai:
      limiter_wait_seconds: 10
    azure_content_safety:
      requests_per_minute: 50
    azure_prompt_shield:
      requests_per_minute: 50
      limiter_wait_seconds: null
```

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `enabled` | bool | `true` | Enable rate limiting |
| `default_requests_per_minute` | int | `200` | Positive rate for any service without its own rate |
| `default_limiter_wait_seconds` | float | `null` | Maximum seconds a call may wait for capacity. Use a finite positive value or leave unset for no cap. |
| `persistence_path` | string | - | CLI only. SQLite path for sharing the count across processes |
| `services` | object | `{}` | Per-service rate limit configurations |

### Service Rate Limit

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `requests_per_minute` | int | No | Positive rate for this service. Inherits `default_requests_per_minute` when unset. |
| `limiter_wait_seconds` | float | No | Finite positive wait cap in seconds. Inherits `default_limiter_wait_seconds` when unset. |

Services inherit each value independently. In the example, `azure_openai`
inherits 120 requests per minute and waits up to 10 seconds per acquisition.
The other two services each get 50 requests per minute and inherit the
30-second wait cap. A service value of `null` inherits the global cap just
like an omitted value. Omitting the global cap or setting it to `null`
allows an unlimited wait unless the service sets a cap. Use a positive,
finite number of seconds for a cap. Zero and quoted numbers are invalid.

### Built-in Service Names

ELSPETH's built-in plugins use these service names for rate limiting:

| Service Name | Used By | Description |
|--------------|---------|-------------|
| `azure_openai` | `llm` source and transform (provider: azure) | Azure OpenAI API calls |
| `openrouter` | `llm` source and transform (provider: openrouter) | OpenRouter API calls |
| `bedrock` | `llm` source and transform (provider: bedrock) | Amazon Bedrock model calls |
| `gateway` | `llm` source and transform (provider: gateway) | Model gateway calls |
| `aws_bedrock_prompt_shield` | `aws_bedrock_prompt_shield` | Bedrock prompt checks |
| `aws_bedrock_content_safety` | `aws_bedrock_content_safety` | Bedrock content checks |
| `aws_textract_document_analysis` | `aws_textract_document_analysis` | Textract document analysis and polling |
| `aws_textract_inline_analysis` | `aws_textract_inline_analysis` | Textract inline analysis |
| `azure_ai_search:<hostname>` | `azure_ai_search` | One rate per endpoint host, for example `azure_ai_search:reports.search.windows.net` |
| `azure_content_safety` | `azure_content_safety` | Azure Content Safety API |
| `azure_content_understanding` | `azure_content_understanding` | Azure Content Understanding analysis and polling |
| `azure_document_intelligence` | `azure_document_intelligence` | Azure Document Intelligence analysis and polling |
| `azure_prompt_shield` | `azure_prompt_shield` | Azure Prompt Shield API |
| `blob_fetch` | `blob_fetch` | Requests for files over HTTP |
| `dataverse_source` | `dataverse` source | Dataverse reads |
| `dataverse_sink` | `dataverse` output | Dataverse writes |
| `power_automate` | `power_automate` source and output | Flow requests share one rate |
| `web_scrape` | `web_scrape` | Page requests to all sites together |

Not yet met: the S3, Azure Blob and database outputs and the S3 and Azure Blob
sources don't ask the limiter. The S3 bucket region check doesn't either.

Match the plugin's service name exactly. For example, an entry named
`azure-openai` leaves `azure_openai` on the defaults.

`web_scrape` has one rate for every site a pipeline reads. With the default, a
single site can receive up to 200 requests per minute. Set a lower rate for
`web_scrape` when a site asks for one.

### How Rate Limiting Works

1. CLI runs use the pipeline's `rate_limit` settings. Web runs use the operator's `execution_rate_limit` settings.
2. The registry creates a limiter when a service first requests one.
3. Plugins acquire tokens before making external calls.
4. When a service reaches its limit, calls wait for capacity up to any configured wait cap.

Two `llm` transforms using Azure share the `azure_openai` allowance. In Web,
all runs and replicas share one count per service in Sessions. Each request
uses its configured rate and counts permissions granted in the last 60
seconds, including those granted before a restart, continuation or rate change.
Startup checks and source reads also use permissions.

On SQLite, Web grants at most 1,500 permits a minute across all services. PostgreSQL has no such limit.

The CLI announces the defaults and service count at run start when rate
limiting is enabled. JSON mode includes a bounded `rate_limit_policy`
summary in the `run_started` event.
See [Landscape](#landscape-schema-epoch-60) for the complete policy.

The request timeout covers the provider call. Waiting for capacity can
extend wall time beyond that timeout. A run shutdown interrupts a pending
wait. Textract's request and polling timeouts exclude these waits.

If the wait cap expires before the first request, nothing is sent.
The refusal records `request_sent=false`, `refusal_category=rate_limiter`,
`service` and `wait_budget_seconds`. A transform routes `limiter_wait_exceeded`
through `on_error` without retrying. In Web, startup checks, input reads,
output checks and writes wait without a cap. Time waiting for Sessions to
answer does not use up the cap. On the command line the cap also applies
to these calls. A refusal during startup, input or output can end the run.
A provider HTTP 429
is a separate response to a request that reached the provider.

For Bedrock Guardrails and Textract, the AWS library can make up to three
attempts per call. Each attempt waits for permission before signing. One
audit record covers the call, with the number of attempts sent and the
sum of all waits. If credentials fail before the first request, the record
still shows at least one attempt. If the wait cap or a credential renewal
failure stops a retry before dispatch, the row and its replay use the last
recorded service or transport error to decide whether to retry. The unsent
retry adds only its wait.

### Example: Azure LLM Pipeline with Rate Limits

```yaml
sources:
  prompts:
    plugin: csv
    on_success: classify_in
    options:
      path: data/prompts.csv
      on_validation_failure: discard
      schema:
        mode: flexible
        fields: ["text: str"]

transforms:
  # First LLM transform
  - name: classifier
    plugin: llm
    input: classify_in
    on_success: summarize_in
    on_error: discard
    options:
      provider: azure
      deployment_name: gpt-4o
      endpoint: ${AZURE_OPENAI_ENDPOINT}
      api_key: ${AZURE_OPENAI_KEY}
      prompt_template: "Classify: {{ row.text }}"
      required_input_fields: [text]
      response_field: classification
      schema:
        mode: observed

  # Second LLM transform - shares rate limit with first
  - name: summarizer
    plugin: llm
    input: summarize_in
    on_success: output
    on_error: discard
    options:
      provider: azure
      deployment_name: gpt-4o
      endpoint: ${AZURE_OPENAI_ENDPOINT}
      api_key: ${AZURE_OPENAI_KEY}
      prompt_template: "Summarize: {{ row.text }}"
      required_input_fields: [text]
      response_field: summary
      schema:
        mode: observed

sinks:
  output:
    plugin: csv
    on_write_failure: discard
    options:
      path: output/results.csv
      schema:
        mode: observed

# Rate limiting - both transforms share this limit
rate_limit:
  enabled: true
  services:
    azure_openai:
      requests_per_minute: 100  # 100 RPM shared across all llm (provider: azure) transforms
```

### Persistence for Distributed Systems

CLI processes can share a count through `persistence_path`. Web refuses
this setting even when limiting is disabled.

```yaml
rate_limit:
  enabled: true
  persistence_path: /shared/rate_limits.db  # SQLite file on shared storage
  services:
    azure_openai:
      requests_per_minute: 100
```

This ensures rate limits are respected across multiple pipeline processes hitting the same external APIs.

### Two-Layer Rate Control (LLM Transforms)

LLM transforms like `llm` (provider: azure, with multiple queries) have **two complementary throttling mechanisms** working at different layers:

| Layer | Mechanism | Purpose | When It Acts |
|-------|-----------|---------|--------------|
| **Client** | `RateLimiter` | Proactive prevention | **Before** each API call |
| **Transform** | `PooledExecutor` with AIMD | Reactive handling | **After** receiving 429 |

These are **defense-in-depth**, not competing systems.

**Request Flow:**

```
                          Row arrives
                               │
                               ▼
              ┌────────────────────────────────┐
              │      BatchTransformMixin       │
              │   (row-level pipelining)       │
              └────────────────────────────────┘
                               │
                               ▼
              ┌────────────────────────────────┐
              │      PooledExecutor            │
              │  (query-level parallelism)     │
              │  - Runs N queries in parallel  │
              │  - AIMD retry on 429           │
              └────────────────────────────────┘
                               │
                               ▼  (for each query)
              ┌────────────────────────────────┐
              │      AuditedLLMClient          │
              │  1. _acquire_rate_limit() ◄────┼── Waits for capacity up to any cap
              │  2. Make API call              │
              │  3. Record to audit trail      │
              └────────────────────────────────┘
                               │
                               ▼
                          Azure API
```

**How each layer works:**

1. **RateLimiter (Proactive)** - Configured in YAML under `rate_limit.services`:
   - Waits for capacity up to any configured cap before sending a request
   - Uses a sliding window (per minute)
   - Shared across all uses of the same service (e.g., `azure_openai`)
   - Reduces 429s by throttling local requests

2. **PooledExecutor AIMD (Reactive)** - Configured in plugin options:
   - Handles 429 errors that slip through (bursts, quota changes, shared quotas)
   - Uses AIMD backoff: multiply delay on 429, subtract on success
   - Retries until `max_capacity_retry_seconds` timeout
   - **Recovers** from 429s gracefully

**Configuration example with both layers:**

```yaml
# Proactive rate limiting (YAML config)
rate_limit:
  enabled: true
  services:
    azure_openai:
      requests_per_minute: 100  # Proactive: block before exceeding this rate

# Reactive handling (plugin options)
transforms:
  - name: multi_query_llm
    plugin: llm
    input: source_out
    on_success: output
    on_error: discard
    options:
      provider: azure
      deployment_name: gpt-4o
      endpoint: ${AZURE_OPENAI_ENDPOINT}
      api_key: ${AZURE_OPENAI_KEY}
      schema: {mode: observed}
      required_input_fields: [text]
      queries:
        - name: classify
          input_fields: {text: text}
          template: "Classify: {{ row.text }}"
        - name: summarize
          input_fields: {text: text}
          template: "Summarize: {{ row.text }}"
      pool_size: 8                      # Concurrent queries per row
      max_dispatch_delay_ms: 5000       # Max AIMD backoff delay (ms)
      max_capacity_retry_seconds: 3600  # Give up after 1 hour of 429s
      # ... other options
```

**Tuning guide:**

| Symptom | Tune This | How |
|---------|-----------|-----|
| Getting 429s frequently | `rate_limit.services.<name>.requests_per_minute` | Lower the RPM |
| Queries too slow (blocking unnecessarily) | `rate_limit.services.<name>.requests_per_minute` | Raise RPM (if quota allows) |
| `limiter_wait_exceeded` before dispatch | `rate_limit.services.<name>.limiter_wait_seconds` | Check the inherited cap and raise the wait budget if appropriate |
| 429 recovery too aggressive | Plugin `max_dispatch_delay_ms` | Increase max backoff |
| 429s causing row failures | LLM transform `max_capacity_retry_seconds` | Increase the wait up to 3600 seconds |

**Key insight:** RateLimiter is your first line of defense (smooth, predictable throttling), while PooledExecutor AIMD is your safety net (handles bursts and quota changes gracefully).

---

## Telemetry Settings

Configure operational telemetry exports (OTLP, Azure Monitor, Datadog, console). Telemetry provides **real-time operational visibility** alongside the Landscape audit trail.

**Key distinction:**
- **Landscape**: Authoritative audit record with complete lineage, persisted forever
- **Telemetry**: Operational visibility, real-time streaming, ephemeral, for dashboards/alerting. Delivery is not guaranteed

```yaml
telemetry:
  enabled: true
  granularity: rows
  backpressure_mode: block
  fail_on_total_exporter_failure: false
  exporters:
    - name: otlp
      options:
        endpoint: http://localhost:4317
        headers:
          authorization: "Bearer ${OTEL_TOKEN}"
```

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `enabled` | bool | `false` | Enable telemetry emission |
| `granularity` | string | `lifecycle` | Event verbosity: `lifecycle`, `rows`, or `full` |
| `backpressure_mode` | string | `block` | How to handle slow exporters: `block` or `drop`. The runtime refuses `slow` |
| `fail_on_total_exporter_failure` | bool | `true` | Crash run if all exporters fail repeatedly |
| `exporters` | list | `[]` | Exporter configurations |

The audit record stores text values inside nested exporter options as
fingerprints. By default these require `ELSPETH_FINGERPRINT_KEY` even when
telemetry is disabled.

### Granularity Levels

| Level | Events Emitted | Volume | Use Case |
|-------|----------------|--------|----------|
| `lifecycle` | Run start/complete, phase transitions | ~10-20/run | Production monitoring |
| `rows` | Lifecycle + row creation, transform completion, gate routing, field-resolution mapping | N × M events | Debugging, progress tracking |
| `full` | Rows + external call details (LLM prompts/responses, HTTP, SQL) | High | Deep debugging with [approved destinations](../guides/telemetry.md#granularity-levels) |

**Choosing a granularity:**

```yaml
# Production: minimal overhead, just run lifecycle
telemetry:
  enabled: true
  granularity: lifecycle
  exporters:
    - name: datadog
      options:
        service_name: elspeth
        env: production
        agent_host: localhost
        agent_port: 8126

# Development: see row-by-row progress
telemetry:
  enabled: true
  granularity: rows
  exporters:
    - name: console
      options:
        format: pretty

# Debugging LLM issues: full call details
telemetry:
  enabled: true
  granularity: full
  exporters:
    - name: console
      options:
        format: json
```

### Backpressure Modes

| Mode | Behavior | Trade-off |
|------|----------|-----------|
| `block` | Wait up to 30 seconds for queue space, then drop the incoming event | Fewer lost events, may slow pipeline |
| `drop` | Evict the oldest queued event to admit the newest when full | No pipeline impact, lossy telemetry |
| `slow` | Reserved | Refused at runtime |

**Recommendation:** Use `drop` in production, so that a run does not wait for monitoring. Use `block` while debugging, to lose fewer events. Neither mode guarantees delivery. The complete record is Landscape.

### Exporter Configuration

Each exporter config has a required name and an `options` block. Exporter-specific keys **must** be placed under `options`.

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `name` | string | **Yes** | `console`, `otlp`, `azure_monitor`, `datadog` |
| `options` | object | No | Exporter-specific settings (see below) |

Keep non-sensitive values in YAML and reference secrets with `${VAR}`. For
example, set `options.endpoint` in YAML and supply `OTEL_TOKEN` through the
environment.

### Built-in Exporter Options

**Console**
```yaml
options:
  format: json   # json | pretty
  output: stdout # stdout | stderr
```

**OTLP**
```yaml
options:
  endpoint: http://localhost:4317   # required
  headers:
    authorization: "Bearer ${OTEL_TOKEN}"  # optional
  batch_size: 100                   # optional
```

The [OTLP exporter](../guides/telemetry.md#otlp-exporter) accepts gRPC text
metadata in `options.headers`. Use ASCII letters, digits, dots, underscores
or hyphens in names. Names must be unique after lowercasing and cannot end
in `-bin`. Values must be printable ASCII strings with no leading or trailing
spaces.

**Azure Monitor**
```yaml
options:
  connection_string: ${APPLICATIONINSIGHTS_CONNECTION_STRING}  # required
  service_name: elspeth                                        # required
  batch_size: 100                                              # optional
```

**Datadog**
```yaml
options:
  service_name: "elspeth"         # required
  env: "production"               # required
  agent_host: "localhost"         # required
  agent_port: 8126                # required
  version: "1.0.0"                # optional
```

### Correlation with Audit Trail

Telemetry events include `run_id` and `token_id` fields that correlate directly with the Landscape audit database. This enables tracing from operational alerts to full lineage investigation.

**Workflow:**

1. **Alert fires** in Datadog/Grafana (e.g., "high error rate on transform X")
2. **Extract `run_id`** from the telemetry event
3. **Investigate with `explain`** command:
   ```bash
   elspeth explain --run <run_id> --database ./runs/audit.db
   ```
4. **Or use the Landscape MCP server** for programmatic access:
   ```bash
   elspeth-mcp --database sqlite:///./runs/audit.db
   # Then: get_failure_context(run_id)
   ```

**Key correlation fields in telemetry events:**

| Field | Description | Maps To |
|-------|-------------|---------|
| `run_id` | Pipeline execution identifier | `runs.run_id` |
| `token_id` | Row instance identifier | `node_states.token_id` |
| `node_id` | Transform/gate instance | `nodes.node_id` |
| `state_id` | Processing state record | `node_states.state_id` |

---

## Checkpoint Settings

Configure crash recovery checkpointing.

```yaml
checkpoint:
  enabled: true
  frequency: every_n
  checkpoint_interval: 100
```

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `enabled` | bool | `true` | Enable checkpointing |
| `frequency` | string | `every_row` | Checkpoint frequency |
| `checkpoint_interval` | int | - | Row interval (required for `every_n`) |

The defaults above are the programmatic fallback for omitted settings. Checked-in
pipeline configs that make durability or performance claims should declare
`checkpoint` explicitly and should record the selected frequency with benchmark
results.

### Frequency Options

| Frequency | Behavior | Trade-off |
|-----------|----------|-----------|
| `every_row` | One checkpoint for each output write | Trigger times of open batches are saved at every write |
| `every_n` | One checkpoint for each output write in which a multiple of N finished rows is reached | Fewer checkpoints when the writes are smaller than N rows |
| `aggregation_only` | The same as `every_row` | None: the two values act alike today |

A checkpoint is made when an output write is durable, at the first row that is
due, and at most once for each write, however many rows it holds. It keeps the
trigger times of open batches. Which rows are finished is recorded with the
write itself, so no frequency loses a finished row after a crash. A run also
makes one checkpoint at its start and one when it is stopped in order.

---

## Retry Settings

Configure retry behavior for transient failures.

```yaml
retry:
  max_attempts: 3
  initial_delay_seconds: 1.0
  max_delay_seconds: 60.0
  exponential_base: 2.0
```

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `max_attempts` | int | `3` | Maximum attempts including the first call |
| `initial_delay_seconds` | float | `1.0` | Initial backoff delay |
| `max_delay_seconds` | float | `60.0` | Maximum backoff delay |
| `exponential_base` | float | `2.0` | Exponential backoff base |

Backoff is `min(initial_delay_seconds * exponential_base^n + jitter, max_delay_seconds)`.
The first backoff uses `n = 0`. Jitter is uniform between 0 and 1 second.
A malformed generation retries without backoff and does not advance `n`.

A follower started with `elspeth join` applies these settings too. Admission
requires the follower's settings to hash equal to the run's, so a transient
failure is retried the same way whichever process claimed the row, and each
attempt is recorded as its own node state.

**The `llm` source.** These settings also cover the one provider call of an
`llm` source. A rate limit (429), a server error (5xx) or a lost connection is
tried again, and every attempt waits on the service's rate limit. The attempts
are recorded in order as calls of the source's `source_load` operation. When
the last attempt fails, the run fails, and `elspeth resume` refuses it because
the source did not finish.

**Retry time and the row's lease.** A row's attempts and backoff waits run
inside one claim, whose lease lasts 300 seconds. The worker renews it at most
once a minute: after each attempt, during a backoff wait and while it waits
for a rate limit, including during AWS retries. It cannot renew it while
waiting for the provider's response. Another worker
therefore takes over the row of a live worker only when the lease has been
expired for longer than 600 seconds plus the longest time that a transform of
the pipeline states for one row, for example the `timeout` of a web request or
the batch wait of an LLM transform. A valid call within that time keeps its
row. The end of input has no time limit of its own: the leader waits as long
as another live worker holds a row, and logs a warning every 15 minutes. The
row of a worker that has died comes back within a few minutes, whatever the
transforms state.
`max_delay_seconds` has no upper bound. A follower waiting out a backoff may
notice that its leader has gone or that the run has finished only when the
wait ends, at most `max_delay_seconds` later.

**An error that is neither retryable nor a row error.** When a transform
raises something the row did not cause and no retry covers (a plugin bug or
an ELSPETH failure), the run stops and that row is left without an outcome.
The run is never recorded as completed over such a row. If the run had
finished reading its source before it stopped, then after you fix the cause,
`elspeth resume` processes the row again from the node where its work started,
under a new attempt number. A row that already has an outcome, including one
routed to `on_error`, is not processed again. As with a reclaimed row,
external calls the failed attempt made may be made again.

The source has been read to the end when, for example, the error came after
an aggregation or collector that holds rows until the end of the source, or on
an `elspeth join` follower while the leader finished reading. If the source
was still being read, resume refuses with `source lifecycle is incomplete`,
because unread source rows may exist. In that case, start a fresh run. See
[Resume Failed Run](../runbooks/resume-failed-run.md#a-row-raised-an-unexpected-error).

---

## Payload Store Settings

Configure storage for large binary payloads. When upgrading to 0.8.23,
provision a new payload directory with the [new Landscape
database](#landscape-schema-epoch-60). Preserve the old pair together.

A payload directory belongs to one Landscape database. ELSPETH refuses it with
any other database, and refuses a new database on the directory of a deleted one.
The default is relative to the working directory, so pipelines that run from the
same folder with separate databases each need their own `base_path`. Pipelines
that use the same database use the same `base_path`.

```yaml
payload_store:
  backend: filesystem
  base_path: .elspeth/payloads
  shared: false
```

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `backend` | string | `filesystem` | Storage backend |
| `base_path` | path | `.elspeth/payloads` | Base path for filesystem backend. One directory for each Landscape database |
| `shared` | boolean | `false` | Set to `true` for a shared mount or if local visibility is uncertain. ELSPETH looks again for a missing payload file for up to a second. If a step reads a file that still does not show, [only that row fails](../runbooks/resume-failed-run.md#the-storage-has-not-shown-this-file-yet). The run still stops if the late file belongs to a `blob_rows` source, holds the run's own records, or is named by a recorded row that another worker or a resume takes over. |

Remove `payload_store.retention_days`, the Web setting
`payload_store_retention_days` and the environment variable
`ELSPETH_WEB__PAYLOAD_STORE_RETENTION_DAYS`. Any value is refused.
See [payload storage and capacity](../runbooks/database-maintenance.md#payload-retention).

---

## Environment Variables

See the [Environment Variables Reference](environment-variables.md) for commonly used environment variables, including:

- **Security variables:** `ELSPETH_FINGERPRINT_KEY` and the variable named by `landscape.export.signing_secret_ref`
- **LLM provider keys:** `OPENROUTER_API_KEY`, `AZURE_OPENAI_API_KEY`
- **Azure service credentials:** Content Safety, Prompt Shield, Blob Storage
- **Telemetry credentials:** `OTEL_TOKEN`, `APPLICATIONINSIGHTS_CONNECTION_STRING`
- **Secret field detection patterns**

Configuration is loaded with this precedence (highest first):
1. Environment variables (`ELSPETH_*`)
2. Config file (settings.yaml)
3. Pydantic schema defaults

Nested environment variables use double underscore: `ELSPETH_LANDSCAPE__URL`.

---

## Expression Syntax

Gate conditions, aggregation triggers, commencement-gate conditions, and
`value_transform` operations and LLM `input_checks`/`result_checks` use a restricted expression language.

Row-scoped expressions (gates, aggregation triggers, `value_transform`
operations) bind a single name, `row`. Commencement-gate conditions run before
any row exists and bind a different set of names —
[Commencement Gates](#commencement-gates) documents them — but they are parsed
by the same grammar, so everything below applies to them too.

### Allowed Constructs

| Construct | Example |
|-----------|---------|
| Field access | `row['field']`, `row.get('field')` |
| Built-in functions | `len()`, `abs()`, `lower()`, `upper()`, `strip()`, `casefold()`, `starts_with()`, `word_count()`, `decimal_within()` |
| Comparisons | `==`, `!=`, `<`, `<=`, `>`, `>=`, `is None`, `is not None` |
| Boolean operators | `and`, `or`, `not` |
| Arithmetic | `+`, `-`, `*`, `/`, `//`, `%` |
| Membership | `in`, `not in` |
| Literals | `True`, `False`, `None`, numbers, strings |
| Ternary | `x if condition else y` |

**`row.get()` does not accept default values.** `row.get('field')` returns `None` if the key is missing. `row.get('field', 'fallback')` is **forbidden** — default values fabricate data the source never provided. Use `row.get('field') is not None` to test for a non-null value.

`starts_with(value, prefix)` requires two strings and tests the exact,
case-sensitive leading prefix, without trimming. An empty prefix matches.
Tuple prefixes, start/end offsets and keyword arguments are unavailable.

`word_count(value)` requires a string and counts tokens separated by runs of
Python-recognized whitespace, including tabs and newlines. Empty or
whitespace-only text has zero tokens; punctuation inside a token does not
split it. This scans the full input and temporarily allocates split tokens.

`decimal_within(left, right, tolerance)` returns whether the absolute difference
of the numbers' decimal spellings is inclusively within the tolerance. It
accepts finite built-in integers/floats, excludes booleans and numeric strings,
and requires a nonnegative tolerance. For example,
`decimal_within(2.35, 2.30, 0.05)` is true. It adds no epsilon and is independent
of ambient Decimal precision. It compares the actual values received: earlier
binary-float calculation artifacts remain, and original source text is not
recovered. Invalid operands produce expression evaluation errors.

These scalar helpers expose no arbitrary string methods, splitting operation,
regex, slice syntax or type-coercion functions.

#### Length of a computed value

A value that an expression makes may be at most 4,194,304 characters or items
longer than the longest value it is made from. The sum over one evaluation
counts, so each `value_transform` operation has its own allowance. A product of
whole numbers may have at most 4,300 digits.

- Reading, comparing and copying a field is allowed at any length, and so is
  putting a long text into a short one: `'Title: %s' % row['text']`.
- Repeating (`*`), joining (`+`), `%` formatting and list, tuple, set and
  mapping literals count. Joining two texts that are both longer than
  4,194,304 characters is therefore refused. A list literal on the right of
  `in` also counts by the size of its contents.
- In `'%s-%s' % (row['a'], row['b'])` only the formatting counts. A mapping
  literal that fills a template counts as well.
- A float in `%` formatting counts as at least 340 characters, unless `%s`,
  `%r` or `%a` writes it.

A value whose length is not known beforehand is refused too, for example with a
template of bytes. The value is not made. The evaluation fails, and the row goes
where the `on_error` of the gate or step says. If you need a longer text, write
the parts to separate fields.

### Forbidden Constructs

| Forbidden | Reason |
|-----------|--------|
| Coercive function calls (`int()`, `str()`, `float()`, `bool()`) | Not needed — the source schema guarantees type safety before expressions run |
| Imports | Security |
| Lambda expressions | Security |
| Comprehensions | Security |
| Attribute access (except `row.get()`) | Security |
| F-strings | Security |

### Type Safety

Type coercion functions like `int()` are not needed in expressions. The source schema handles type conversion at the boundary — by the time data reaches a gate or trigger, fields already have the types declared in the schema:

```yaml
sources:
  transactions:
    plugin: csv
    on_success: raw_data
    options:
      path: data/transactions.csv
      on_validation_failure: discard
      schema:
        mode: flexible
        fields:
          - "amount: int"  # CSV strings are coerced to int at load time

gates:
  - name: threshold
    input: raw_data
    condition: "row['amount'] > 1000"  # amount is guaranteed to be int here
    routes:
      "true": high_values
      "false": output
    on_error: discard
```

---

## Complete Example

Load `OTEL_TOKEN` and the [fingerprint key](environment-variables.md#elspeth_fingerprint_key)
from your secret store. This example sends telemetry to a local collector on port 4317.

```yaml
# Sources - where data comes from (one or more named sources)
sources:
  transactions:
    plugin: csv
    on_success: raw_data
    options:
      path: data/transactions.csv
      schema:
        mode: fixed
        fields:
          - "id: int"
          - "amount: int"
          - "customer_id: str"
      on_validation_failure: quarantine

# Sinks - where data goes
sinks:
  output:
    plugin: csv
    on_write_failure: discard
    options:
      path: output/normal.csv
      collision_policy: fail_if_exists
      schema:
        mode: observed

  high_values:
    plugin: csv
    on_write_failure: discard
    options:
      path: output/high_values.csv
      collision_policy: fail_if_exists
      schema:
        mode: observed

  quarantine:
    plugin: csv
    on_write_failure: discard
    options:
      path: output/quarantine.csv
      collision_policy: fail_if_exists
      schema:
        mode: observed

# Transforms
transforms:
  - name: enricher
    plugin: field_mapper
    input: raw_data
    on_success: flagging_in
    on_error: quarantine
    options:
      schema:
        mode: observed
      mapping:
        customer_id: account_id

  - name: flag_large_orders
    plugin: value_transform
    input: flagging_in
    on_success: enriched
    on_error: quarantine
    options:
      schema:
        mode: observed
      operations:
        - target: is_large_order
          expression: "row['amount'] >= 1000"

# Gates - routing decisions
gates:
  - name: amount_threshold
    input: enriched
    condition: "row['amount'] > 1000"
    routes:
      "true": high_values
      "false": output
    on_error: discard

# Audit trail
landscape:
  enabled: true
  backend: sqlite
  url: sqlite:///./runs/audit.db
  export:
    enabled: false

# Operational settings
concurrency:
  max_workers: 4

checkpoint:
  enabled: true
  frequency: every_row

retry:
  max_attempts: 3
  initial_delay_seconds: 1.0
  max_delay_seconds: 60.0
  exponential_base: 2.0

rate_limit:
  enabled: true
  default_requests_per_minute: 200
  services:
    azure_openai:
      requests_per_minute: 100

payload_store:
  backend: filesystem
  base_path: .elspeth/payloads
  shared: false

telemetry:
  enabled: true
  granularity: rows
  exporters:
    - name: console
      options:
        format: pretty
    - name: otlp
      options:
        endpoint: http://localhost:4317
        headers:
          authorization: "Bearer ${OTEL_TOKEN}"
```

---

## See Also

- [Your First Pipeline](../guides/your-first-pipeline.md) - Getting started tutorial
- [Docker Guide](../guides/docker.md) - Container deployment
- [PLUGIN.md](../../PLUGIN.md) - Plugin development
