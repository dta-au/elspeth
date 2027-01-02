# Environment Variables Reference

This page covers common settings. For [identity, sign-in and quotas](configuration.md#identity-and-single-sign-on), see the configuration reference. The [WebSettings fields](../../src/elspeth/web/config.py) give the complete Web list. Use `ELSPETH_WEB__` followed by the uppercase field name.

---

## Table of Contents

- [Automatic .env Loading](#automatic-env-loading)
- [Required Variables](#required-variables)
- [Optional Variables](#optional-variables)
- [LLM Provider Variables](#llm-provider-variables)
- [Web Deployment Variables](#web-deployment-variables)
- [Web LLM Configuration](#web-llm-configuration)
- [Custom LLM Endpoints](#custom-llm-endpoints)
- [AWS Service Variables](#aws-service-variables)
- [Azure Service Variables](#azure-service-variables)
- [Telemetry Variables](#telemetry-variables)
- [Secret Field Detection](#secret-field-detection)
- [Example .env File](#example-env-file)
- [Security Best Practices](#security-best-practices)
- [Skipping .env Loading](#skipping-env-loading)
- [Docker and CI/CD](#docker-and-cicd)

---

## Automatic .env Loading

An `elspeth` command loads the `.env` file of the folder you start it in. This eliminates the need to manually `source .env` before running pipelines.

**How it works:**

1. The command looks for `.env` in the folder you start it in, and in no other folder
2. `--env-file PATH` before the command loads that file instead
3. A line on stderr gives the path of the file whose variables were loaded: `Environment loaded from /path/to/.env`
4. Existing environment variables are **not** overwritten

Commands run with `--managed` load no `.env` file. The LiteLLM library has a
`.env` search of its own, which ELSPETH keeps off by setting
`LITELLM_MODE=PRODUCTION` unless you export another value.

---

## Required Variables

| Variable | Purpose | When Required |
|----------|---------|---------------|
| `ELSPETH_FINGERPRINT_KEY` | Secret fingerprinting | Config contains API keys or passwords, or a web address in a row or redirect needs a fingerprint |
| `ELSPETH_SIGNING_KEY` | Example signed audit-export key | Named by `landscape.export.signing_secret_ref` when `signing_mode: hmac_sha256` |

### ELSPETH_FINGERPRINT_KEY

Used to HMAC-hash API keys and passwords before storing them in the audit trail. This ensures secrets are never stored in plain text while still allowing verification of which credentials were used. The exception is `ELSPETH_ALLOW_RAW_SECRETS=true`, which is for development only. In that mode, if the key is absent, ordinary credential-named string options are stored as written, while a database URL records only that a password is present.

By default, ELSPETH will refuse to run without this key if your config contains API keys. This prevents accidental secret leakage to audit databases.
The same holds for a fixed web address with a credential in its query, such as `?api_key=...`, `?sig=...`, `?jwt=...` or the `?code=...` of an Azure function, in the `url` of `web_scrape` or `blob_fetch`.
If a row supplies the address or a redirect leads to it, a missing key fails only that row. The reason names the variable and omits the address.

For a new installation, generate the key once with `openssl rand -hex 32`.
Save it in your secret store before the first run. For local development,
an untracked `.env` in the directory where you start the CLI can hold a
separate development key. Load the same value as `ELSPETH_FINGERPRINT_KEY`
for each run, resume and verification in that environment.

With a fingerprint key, the id of a step and the configuration hashes of a run
are made from the options of the step, with a fingerprint in the place of each
credential. A fingerprinted run is therefore resumed with the options, the
passwords and the fingerprint key that it started with. With another password
or key, or with a key for a run that started without one, the resume is refused
before anything is written. The message names the steps and options concerned;
put the old values back and the run goes on. Before you change the key, let
interrupted runs finish. Replay and verify of a finished fingerprinted run need
the same passwords and the same key too: with another one they end with exit
code 4 and "Replay execution settings differ", and with the old values they run.
A run does not depend on the key if its options hold no text under a
credential-like name, such as `api_key` or `customer_key`, no database URL with a
password, no configured `web_scrape` request headers, no web address
with a credential in its query and no text values inside nested telemetry
exporter options. The audit record stores those text values as fingerprints
and by default requires `ELSPETH_FINGERPRINT_KEY` even when telemetry is disabled.
Without a key, in developer mode, the id reads credential-named options as the audit record holds
them. In developer mode without a fingerprint key, a changed password in a
database URL is not noticed during resume.

### ELSPETH_SIGNING_KEY

An example name for the HMAC key used to sign audit exports. Set the variable named by `landscape.export.signing_secret_ref` when `signing_mode` is `hmac_sha256`.

---

## Optional Variables

| Variable | Purpose | Default |
|----------|---------|---------|
| `ELSPETH_ALLOW_RAW_SECRETS` | Allow missing fingerprint key (development only) | `false` |
| `ELSPETH_KEYVAULT_ALLOWED_VAULT_URLS` | Pin `secrets.vault_url` to exact vaults | unset (approved-suffix check only) |
| `ELSPETH_LANDSCAPE__URL` | Override the CLI pipeline’s `landscape.url` | `sqlite:///./data/audit.db` when omitted from settings |
| `ELSPETH_DATABASE_URL` | Landscape MCP connection when `--database` is omitted | unset |
| `ELSPETH_WEB__REGISTRATION_MODE` | Local-auth registration mode: `open`, `email_verified`, or `closed` | `open` |
| `ELSPETH_WEB__WORKFLOW_GOVERNANCE` | Workflow-governance mode and readiness prerequisites: `off` or `on` | `off` |
| `ELSPETH_WEB__PUBLIC_BASE_URL` | Public origin used to generate email-verification links on non-local hosts | unset |

### ELSPETH_ALLOW_RAW_SECRETS

**Development only.** When set to `true`, allows running pipelines without `ELSPETH_FINGERPRINT_KEY` even when configs contain secrets. Without the key, credential-named string options are stored as written. A configured fingerprint key still applies.

Power Automate secrets and configured `web_scrape` request headers still
require `ELSPETH_FINGERPRINT_KEY` in this mode. Their HMAC fingerprints preserve request identity for replay and
verify without exposing header values through an unkeyed digest.

**Never use in production.** This is intended only for local development and testing.

### ELSPETH_KEYVAULT_ALLOWED_VAULT_URLS

**Deployment-owned Key Vault allowlist.** A comma- or whitespace-separated list of exact Key Vault URLs. When set, a `secrets.vault_url` that is not an exact match is refused before any Key Vault call — closing the residual risk that a settings file points ELSPETH's Azure credentials at a real but foreign vault (e.g. one in another tenant).

Set this at the deployment/host level, **never** in pipeline YAML. When unset, `vault_url` is still restricted to approved Azure Key Vault host suffixes (`.vault.azure.net` and its sovereign-cloud variants). See the [Key Vault runbook](../runbooks/configure-keyvault-secrets.md) for details.

```bash
export ELSPETH_KEYVAULT_ALLOWED_VAULT_URLS="https://elspeth-prod-vault.vault.azure.net"
```

### ELSPETH_WEB__REGISTRATION_MODE

Controls local Composer registration. `open` creates active local users
immediately, `email_verified` creates pending users and writes one-use
verification links to `data/email-verifications.jsonl`, and `closed` disables
self-registration. A verification link verifies the address. The user then signs
in with their password, and the account waits for an administrator from that
first sign-in on.

Non-local `email_verified` deployments must also set
`ELSPETH_WEB__PUBLIC_BASE_URL` to a public origin, for example
`https://elspeth.example.gov.au`. The value must be an origin only: no path,
query, or fragment.

### ELSPETH_WEB__WORKFLOW_GOVERNANCE

Set `on` to enable review and the library. Every run then needs approval of
that exact pipeline version by an approver other than its author. Otherwise
start returns HTTP 409. With governance on, `/api/ready` reports not ready
until you set `ELSPETH_WEB__COMPARTMENT_ID` and, for local sign-in, set
`ELSPETH_WEB__REGISTRATION_MODE` to `closed` or `email_verified`.
A failed readiness check leaves governance on. Settings validation rejects
a blank compartment marking.

---

## LLM Provider Variables

Reference these names with `${VAR}` in CLI/batch plugin options. For the
credentials used by Composer and server-scoped LLM profiles, see [Web LLM Configuration](#web-llm-configuration).

### OpenRouter

| Variable | Purpose |
|----------|---------|
| `OPENROUTER_API_KEY` | API key for OpenRouter LLM service |

Used by the `llm` transform (provider: openrouter).

### Azure OpenAI

| Variable | Purpose |
|----------|---------|
| `AZURE_OPENAI_API_KEY` | API key for Azure OpenAI service |
| `AZURE_OPENAI_ENDPOINT` | Azure OpenAI resource endpoint URL |

Used by `llm` (provider: azure) transforms.

**Endpoint format:** `https://example-resource.openai.azure.com`

## Web Deployment Variables

These variables define the web process's deployment and persistence contract.
See the [deployment platform matrix](deployment-platforms.md) before selecting
a target.

| Variable | Allowed values / purpose |
| --- | --- |
| `ELSPETH_WEB__DEPLOYMENT_TARGET` | `default`, `docker-compose`, `linux-systemd`, `aws-ecs`, `azure-container-apps`, or `kubernetes`. `azure-container-apps` ships a Bicep bundle under `deploy/azure-container-apps/` for the supported Single/sticky configuration. |
| `ELSPETH_WEB__DEPLOYMENT_STATE_MODE` | `auto`, `sqlite-single`, or `external-postgresql`. Production cloud targets require `external-postgresql`; native Linux can use `sqlite-single` on one host. |
| `ELSPETH_WEB__TRUSTED_PROXY_HOSTS` | JSON array of numeric IP addresses or strict CIDR networks for the peers allowed to supply `X-Forwarded-For` and `X-Forwarded-Proto`. Default `[]` ignores forwarding headers. Wildcards, unspecified addresses, hostnames, and all-address networks are refused. Configure the actual connecting proxy peers; ingress must overwrite untrusted client forwarding headers and the backend must be inaccessible to public clients. `FORWARDED_ALLOW_IPS` does not override this setting. |
| `ELSPETH_WEB__INSTANCE_ID` | Optional. Pins the identity this process presents on every response (`X-Elspeth-Instance`), in `/api/system/status`, and as the owner of the session-operation fences it acquires. 1-128 characters of `[A-Za-z0-9._-]` with a leading alphanumeric. Leave unset in production: each process mints a fresh `web-<uuid4>` at startup, which is what keeps two replicas distinguishable. |
| `ELSPETH_WEB__SESSION_DB_URL` | Session database URL. External mode requires PostgreSQL. |
| `ELSPETH_WEB__LANDSCAPE_URL` | Landscape database URL. Keep it distinct from the session database. |
| `ELSPETH_WEB__DATA_DIR` | Persistent application data directory. |
| `ELSPETH_WEB__PAYLOAD_STORE_PATH` | Persistent payload directory. Payload persistence is separate from database persistence. |
| `ELSPETH_WEB__SECRET_KEY` | Required session-token signing secret. Generate at least 32 random bytes once with `openssl rand -hex 32`. Save it in your secret store and reuse it across restarts. |
| `ELSPETH_WEB__SHAREABLE_LINK_SIGNING_KEY` | Required base64-encoded shareable-link signing key. Generate once with `openssl rand -base64 32`. Save it in your secret store and reuse it across restarts. |
| `ELSPETH_WEB__SECRET_WIRING_ALLOWLIST` | JSON array of allowed destinations. The default `[]` permits none. For example `[{"secret":"AZURE_CONTENT_SAFETY_KEY","component_type":"transform","plugin":"azure_content_safety","option_key":"api_key"}]`. Model steps in the Web take their key from their profile and refuse an `api_key` option. Azure Blob SAS and service-principal rules require `secret` and `origin`; managed-identity rules use `option_key: "use_managed_identity"`, omit `secret`, and require `origin`. |
| `ELSPETH_WEB__COMPOSER_MAX_COMPOSITION_TURNS` | Required positive maximum for Composer build/revision turns. The standalone Docker example uses `15`. |
| `ELSPETH_WEB__COMPOSER_CONTEXT_MAX_PROMPT_TOKENS` | Required positive prompt-token limit of the model gateway in front of the Composer. There is no default; the server will not start without it. To keep its conservative token estimate under this limit, the Composer leaves out history: earlier turns of the conversation only, never the turn in progress. This applies to compose-loop, planner and advisor requests. A request still over the estimate once no history is left to leave out is sent and recorded as over the estimate (`over_estimate`); the estimate never stops a request. For compose-loop and planner requests only `COMPOSER_PLANNER_MAX_REQUEST_BYTES` refuses one. The advisor leaves out earlier turns by age (see "Advisor input allowance" below for its other bounds) and does not use the shed marks or the byte maximum. When the provider or gateway rejects a compose-loop, planner, optional reply or advisor review request as over the model's context limit, or a provider or proxy refuses it with HTTP 413, the request is sent once more with every earlier turn left out; it is never resent unchanged. On the direct Anthropic route a 413 is not recognised and stays an ordinary rejected request. A context-limit rejection is recognised from a structured code in the provider's error, from the client library's context-window exception (which the library assigns on some routes by matching the provider's message), or from a fixed list of gateway wordings; one recognised by none of these fails as an ordinary provider error. If the resend is rejected too: a compose-loop or planner turn is refused as too large (as it is when there was no earlier turn to leave out), the optional reply is reported unavailable as before, and the advisor review is recorded as a rejected request. The standalone Docker example uses `200000` as a placeholder; set your gateway's actual limit. |
| `ELSPETH_WEB__COMPOSER_CONTEXT_SHED_ABOVE` | Optional fraction of the token cap above which the compose loop and planner omit earlier assistant prose and escape-hatch transcript events. The default is `0.85`. Must be above 0 and at most 1. |
| `ELSPETH_WEB__COMPOSER_CONTEXT_SHED_TO` | Optional target fraction of the token cap. If protected content exceeds this target, shedding aims for the high mark. Omitted prose and events stay out until the full request fits this target and the byte limit. Each request reconsiders earlier user messages, omitting the oldest first only to meet the token estimate or byte limit. A size retry keeps earlier turns out for the rest of that turn, and the reply stage respects the latest omissions. The default is `0.60`. Must be above 0 and below `COMPOSER_CONTEXT_SHED_ABOVE`. |
| `ELSPETH_WEB__COMPOSER_PLANNER_MAX_REQUEST_BYTES` | Optional positive maximum bytes per compose-loop or planner provider request, measured as sent (the JSON of its messages and tools). When unset, it is 8 bytes per token of `COMPOSER_CONTEXT_MAX_PROMPT_TOKENS` (1,600,000 for a 200,000-token limit), the largest request that could fit that limit at any plausible tokenization; before 0.8.18 the default was a fixed `983040` (960 KiB). An explicit value is used as set. When a gateway or proxy in front of the model limits request bodies, set this below that limit. It is the only limit that refuses one of these requests: a request still over it once every earlier turn is left out is refused, and the turn in progress is never cut to fit. Advisor and review calls are not bounded by it. |
| `ELSPETH_WEB__COMPOSER_MAX_DISCOVERY_TURNS` | Required positive maximum for Composer discovery turns. The standalone Docker example uses `10`. |
| `ELSPETH_WEB__COMPOSER_TIMEOUT_SECONDS` | Required positive Composer timeout in seconds. The standalone Docker example uses `300.0`. |
| `ELSPETH_WEB__COMPOSER_RATE_LIMIT_PER_MINUTE` | Required positive per-user Composer request limit. The standalone Docker example uses `60`. |
| `ELSPETH_WEB__EXECUTION_RATE_LIMIT` | Optional [rate limit settings](configuration.md#rate-limit-settings) JSON, for example `{"default_requests_per_minute":120,"services":{"openrouter":{"limiter_wait_seconds":10}}}`. Sessions counts external calls per service across all Web runs, independently of the per-user Composer limit. Omit `persistence_path` even when limiting is disabled. |
| `WEB_CONCURRENCY` | Web worker count. Set exactly `1` for every supported deployment. |

For local SQLite files, any overrides of `ELSPETH_WEB__SESSION_DB_URL`
and `ELSPETH_WEB__LANDSCAPE_URL` must name [plain files](configuration.md#database-urls)
without query options. Use distinct files for sessions, Landscape and local
authentication. Symlink targets and hard links to another store are refused.

For `aws-ecs`, both PostgreSQL URLs require `sslmode=verify-full` and
`sslrootcert=/etc/elspeth/rds/global-bundle.pem`. Startup and
`elspeth doctor aws-ecs` refuse missing or different values for either
setting before opening a database connection.

Set `ELSPETH_WEB__OPERATOR_TELEMETRY=aws-otlp`
and supply the six corresponding settings with prefix `ELSPETH_WEB__OPERATOR_TELEMETRY_`
and suffixes `ENVIRONMENT`, `RELEASE`, `ECS_CLUSTER`, `ECS_SERVICE`,
`TASK_DEFINITION_FAMILY` and `TASK_DEFINITION_REVISION`.

For `azure-container-apps`, both PostgreSQL URLs need `sslmode=verify-full`
and `sslrootcert=system` or an absolute CA file path. Specify these directly
in the URL. See the [Azure installation guide](../runbooks/azure-container-apps-cold-install.md#4-store-secrets-in-key-vault)
for the query parameters and credential encoding rules.

The image includes both PostgreSQL clients, not the PostgreSQL server. Use
`postgresql+psycopg://` for psycopg v3 or `postgresql+psycopg2://` for
psycopg2. Initialize new external databases once with
`elspeth doctor deployment --init-schema`; ordinary web startup validates but
does not create schemas.

---

## Web LLM Configuration

The web application has **three independent LLM surfaces**. Configuring one
does not configure the others, and a deployment that sets only some of them
fails in the specific ways described below. All of these settings are read
once at startup: restart the web service after changing any of them.

| Surface | What it powers | Configured by |
| --- | --- | --- |
| Composer primary model | The Composer chat/tool loop that authors pipelines | `ELSPETH_WEB__COMPOSER_MODEL` |
| Composer advisor model | The mandatory independent reviewer inside the compose loop | `ELSPETH_WEB__COMPOSER_ADVISOR_MODEL` |
| Operator LLM profiles | The `llm` source and transform inside web-authored pipelines | `ELSPETH_WEB__LLM_PROFILES` |
| Default LLM profile | The deployment's standard profile: offered first to authors, used by the Composer's worked examples, and the one the first-run tutorial runs on | `ELSPETH_WEB__DEFAULT_LLM_PROFILE` |

### Composer models

`ELSPETH_WEB__COMPOSER_MODEL` and `ELSPETH_WEB__COMPOSER_ADVISOR_MODEL` are
LiteLLM model identifiers. Use a provider-prefixed form (`bedrock/...`,
`openrouter/...`); the provider is inferred from the prefix. Unprefixed
`gpt-*`, `o1*`, `o3*`, and `o4*` names infer OpenAI, and unprefixed `claude*`
names infer Anthropic; any other unprefixed name makes the Composer
unavailable with a provider-inference error.

At startup, ELSPETH loads LiteLLM to check the primary and advisor routes.
For each role, the provider LiteLLM resolves from the model and endpoint
must match the provider inferred from the model. If they differ, startup
stops and names both providers. Use `bedrock/<model-id>` for Bedrock. If an
`azure_ai/` model resolves to Azure OpenAI, use `azure/<deployment>` for that
endpoint. Unset `USE_LITELLM_PROXY` if it redirects a role to an unintended
provider.

The defaults (`gpt-5.5` primary, `anthropic/claude-sonnet-4-6` advisor) are
development conveniences. Production deployments should set both explicitly.

Composer sampling is configured separately from pipeline profiles.
`ELSPETH_WEB__COMPOSER_TEMPERATURE` and `ELSPETH_WEB__COMPOSER_SEED` default
to unset: Composer omits them from provider requests. An explicit temperature
from `0.0` to `2.0` or integer seed is forwarded unchanged. These settings are
shared by the primary model, advisor and auto-title; choose values supported
by every configured route, or leave them unset. Reasoning models do not
universally require zero; see [sampling compatibility](configuration.md#environment-configuration).
Composer and advisor must be reasoning models. The reasoning-effort settings
(`ELSPETH_WEB__COMPOSER_DISCOVERY_REASONING_EFFORT`,
`ELSPETH_WEB__COMPOSER_CANDIDATE_REASONING_EFFORT`,
`ELSPETH_WEB__COMPOSER_ADVISOR_REASONING_EFFORT`) accept `low`, `medium` or
`high`; `none` is refused at startup. Every composer-plane request carries the
hint, and a model, provider or gateway that cannot honour it refuses the
request rather than running it unhinted. Some models accept a temperature only
with reasoning disabled (for example OpenAI GPT-5.1/5.2), so on those routes
leave `ELSPETH_WEB__COMPOSER_TEMPERATURE` unset. Behind the ELSPETH LLM gateway,
the gateway adapter must declare the `reasoning` capability, and a GPT-5.4+-named
model alias is bridged by LiteLLM to `/v1/responses`, which the gateway does not
serve: name the alias something else.

Custom endpoints may route on an operator-defined deployment alias that is
absent from the pricing catalogue. Set `ELSPETH_WEB__COMPOSER_PRICING_MODEL`
and `ELSPETH_WEB__COMPOSER_ADVISOR_PRICING_MODEL` independently to the matching
LiteLLM catalogue identities. These optional settings affect fallback cost
calculation only; routing names and requested/returned model audit fields are
preserved, and `pricing_model` records the effective billing identity. Each
role uses its routing identity when its pricing override is
unset. A missing catalogue price remains unavailable, never zero.

For example, when both roles use the approved Azure deployment through a
configured OpenAI-compatible endpoint:

```bash
ELSPETH_WEB__COMPOSER_MODEL=openai/gpt-5.6-sol-datazone
ELSPETH_WEB__COMPOSER_PRICING_MODEL=azure/gpt-5.6-sol
ELSPETH_WEB__COMPOSER_ADVISOR_MODEL=openai/gpt-5.6-sol-datazone
ELSPETH_WEB__COMPOSER_ADVISOR_PRICING_MODEL=azure/gpt-5.6-sol
ELSPETH_WEB__COMPOSER_ALLOW_SAME_ADVISOR_MODEL=true
```

The operator must select the catalogue entry matching the actual deployment's
model and billing terms. An alias containing a region or date does not create
a catalogue entry.

**The two models must differ by default.** The advisor is the independent reviewer of
the primary Composer's work, so the service refuses to start when both
resolve to the same canonical model id. Distinctness is checked on the final
path segment, so a provider prefix cannot mask a same-model pairing:
`openai/gpt-5.5` and `openrouter/openai/gpt-5.5` count as the
same model.

To explicitly allow the same model for both roles, set
`ELSPETH_WEB__COMPOSER_ALLOW_SAME_ADVISOR_MODEL=true` (default: `false`),
or `composer_allow_same_advisor_model=True` when constructing `WebSettings`.
This accepts the shared model's correlated blind spots. The advisor remains
mandatory and still makes its own provider calls; endpoint and credential
settings remain separate for each role. For example:

```bash
ELSPETH_WEB__COMPOSER_MODEL=openai/gpt-5.5
ELSPETH_WEB__COMPOSER_ADVISOR_MODEL=openai/gpt-5.5
ELSPETH_WEB__COMPOSER_ALLOW_SAME_ADVISOR_MODEL=true
```

Restart the web service after changing these settings.

Composer and advisor also require independently configured authoring prompt
guards:

| Variable | Purpose |
| --- | --- |
| `ELSPETH_WEB__COMPOSER_PROMPT_GUARD` | JSON object configuring the guard for primary Composer requests. Supply it through secret injection. |
| `ELSPETH_WEB__COMPOSER_ADVISOR_PROMPT_GUARD` | The same, independently, for advisor requests. |
| `ELSPETH_WEB__COMPOSER_PROMPT_GUARD_MODE` | `required` (default): protected authoring is refused while a guard is not configured. `debug-when-unconfigured`: authoring proceeds without a guard and each request is recorded as `debug_bypass`. |

`debug-when-unconfigured` is for development and debugging only. Authoring is
unprotected while it applies, so do not set it in production. It takes effect
only for a role whose guard is not configured: it never bypasses a configured
guard's block, timeout, service failure or invalid response. To debug without
a guard on a deployment that has one, clear that role's object (a literal JSON
`null`) as well as setting the mode. Restart the web service after changing
either. See [Composer prompt guard](composer-prompt-guard.md) for the
endpoint/credential objects and the failure behaviour.

Unless a role has a [paired endpoint and key](#pointing-composer-at-your-own-openai-compatible-endpoint),
its credentials come from the web process environment. Check the inferred
provider for each role.

| Inferred provider | Required environment variable |
| --- | --- |
| `bedrock` | None. LiteLLM uses the ambient AWS credential chain (ECS task role, instance profile, `AWS_*` variables). Never inject static access keys, profiles, or endpoint overrides. |
| `openrouter` | `OPENROUTER_API_KEY` |
| `openai` | `OPENAI_API_KEY` |
| `anthropic` | `ANTHROPIC_API_KEY` |
| `azure` | One of `AZURE_API_KEY`, `AZURE_OPENAI_API_KEY`, or `AZURE_AD_TOKEN` |
| `azure_ai` | `AZURE_AI_API_KEY` |

At startup and before dispatch, ELSPETH checks provider environment settings
that can supply request headers. This includes shared `OPENAI_*` and
`LITELLM_*` settings on every supported route. If a value fails the HTTP
client's header checks, correct or unset the reported variable and restart
the service. Check `LITELLM_USER_AGENT` for line breaks if the `User-Agent`
header is refused. Local file paths such as `OPENAI_IDENTITY_TOKEN_FILE`
can contain non-ASCII characters.

A missing or empty required key does not stop the service: the Composer is
reported unavailable, with the missing variable named, through the sanitized
`GET /api/system/status` surface, and compose requests fail until the key is
provided.

At startup the service also sends short probe requests to the Composer
models (`ELSPETH_WEB__COMPOSER_BOOT_PROBE_ENABLED`, default `true`), built
exactly as production builds them: the planner model receives the compose
loop's full tool list and, separately, the pipeline planner's tool list, each
stamped with the strict tool contracts its route sends (see
`ELSPETH_WEB__COMPOSER_STRICT_TOOLS` below), and the advisor model receives
its structured-output request. When the advisor's route sends strict
contracts, the advisor model also receives the pipeline planner's
escape-hatch request (`hatch_terminal`): the pipeline planner's full tool
list, stamped for the advisor's route, as a
16-token check that the request is accepted. A provider *bad request* — for
example a model that rejects the configured
`ELSPETH_WEB__COMPOSER_TEMPERATURE` or `ELSPETH_WEB__COMPOSER_SEED`, or a
tool schema — fails startup, because that is a fixable operator
configuration error. The one exception is a rejected `hatch_terminal`
request: it is logged as `composer_boot_probe_rejected_nonfatal` and boot
continues, and escape-hatch turns on that route fail until the route or
`ELSPETH_WEB__COMPOSER_STRICT_TOOLS` is changed. All probe requests share one
45-second deadline, and each planner-model request (including
`hatch_terminal`) is also capped at 5 seconds. Timeouts and transient
provider, auth, or network failures do not block boot; they are logged as
`composer_boot_probe_transient_failure` (tool schemas or structured-output
conformance unverified at boot), and the Composer is exercised again at
first use.

**Not yet met in 0.8.22:** startup builds these requests but sends none of
them, and logs `composer_boot_probe_not_qualified`. It does not verify
provider access or tool contract acceptance. Check both yourself before you
open the service to users.

The routes each Composer role resolved to are logged once at
startup as `composer_tool_contract_resolved`.

### Advisor input allowance

`ELSPETH_WEB__COMPOSER_ADVISOR_MAX_PROMPT_TOKENS` keeps its existing name and
default of `4000`. It is a rough input-cost proxy: ELSPETH multiplies the value
by four and counts rendered characters, including framing and escaping. It
does not measure provider tokens, the model's context window or available
account credit.

Public `request_advisor_hint` calls apply this allowance to their complete
variable user message. Backend EARLY and END checkpoints apply it only to the
rendered optional pipeline-summary contribution. Optional evidence is fitted
by whole lines with explicit omission counts. Mandatory checkpoint instructions,
request/candidate publication evidence and prior review context stay intact;
they do not spend that optional allowance. A scoped graph review does not
certify omitted evidence or grant permission to publish a candidate reply.

In 0.8.9 this replaces the inherited complete-variable-message checkpoint
limit for both default and explicitly configured old values. Required reviews
with longer mandatory evidence can now reach the provider, increasing cost or
latency despite unchanged call, retry, output and time limits. Required prompt
guards, actual quota admission, evidence binding and fail-closed publication
remain in force. Daily quotas compare recorded usage; they do not reserve the
next call's input/output tokens or guarantee context fit. The operator remains
responsible for the selected model and gateway's actual capacity. Restart the
service after changing the setting.

### Advisor reply cap and timeout

`ELSPETH_WEB__COMPOSER_ADVISOR_MAX_COMPLETION_TOKENS` (default `16384`) is the
completion-token cap sent with every advisor request. A checkpoint reviews a
whole build, and the model's reasoning tokens are drawn from the same cap as
its verdict. A reply that reaches the cap before it states a verdict is
recorded with finish reason `length`, and every advisor call record carries
the cap it sent (`max_completion_tokens_requested`). The completion check then
says the reply ran out of room, names this setting and gives the cap that was
sent.

`ELSPETH_WEB__COMPOSER_ADVISOR_TIMEOUT_SECONDS` (default `180`) bounds each
advisor provider call. A call never waits longer than the time left in the
turn (`ELSPETH_WEB__COMPOSER_TIMEOUT_SECONDS`), whichever is smaller.

The defaults were `8192` and `60` before 0.8.16. An explicit setting is used
as given. A cap above the model's own output limit may be rejected by the
provider, and startup cannot detect it; a rejected advisor request blocks
completion as a rejected request. Restart the service after changing either
setting.

### Validation reuse within a compose call (`ELSPETH_WEB__COMPOSER_VALIDATION_REUSE_ENABLED`)

Default `true`. Within one compose call, the Composer can hand back a
validation verdict it has already computed for the same state object instead
of computing it again. This covers two validations:

- The runtime preflight of a state that references an uploaded or
  composer-created file (a `blob_ref`). Before every reuse ELSPETH reads again
  each referenced file's metadata record, the stored file's size, modification
  time, change time and inode, the user's secret inventory (names and
  availability, not values), and every source, sink and `provider_config`
  path as the path allowlist resolves it, symbolic links included. Every
  value must equal what was read immediately before and after the verdict was
  computed, and the file rows the computation itself read must match too.
  Otherwise the preflight runs again. A state whose own options wire a
  secret reference is never reused, because its verdict depends on the
  secret's value. A state that gets a credential from an operator profile can
  be reused: its preflight resolves that credential, and the reuse checks it
  only through the secret inventory (names and availability, never values),
  so a value replaced under the same name is seen at the next compute. A
  failed preflight is never reused. A reuse is not made after the caller's deadline;
  the call fails with the same timeout a fresh preflight would.
- The policy view's authoring validation of the same state object.

Any composer tool call that can change the pipeline, a secret or a file ends
every reuse in that compose call, whether the call succeeded or not. Nothing
is reused across compose calls.

What was compared before this shipped, on synthetic graphs: every verdict
field of each validation with reuse on and off across scripted rounds,
including rounds that change secrets, stored file bytes and sink paths, and
rounds with an expired deadline. That comparison is evidence for those
scripts, not for every state.

Reuse is visible in telemetry. `composer.runtime_preflight.reused` counts
verdicts handed back (attribute `layer`: `runtime_preflight` or
`policy_view`); `composer.runtime_preflight.total` still counts only
preflights actually computed. `composer.runtime_preflight.reuse_declined`
counts runtime-preflight verdicts computed with reuse on that were not kept
for reuse, by `reason` (for example `evidence_read_failed`,
`secret_ref_sites` or `evidence_changed`); a steady stream of
`evidence_read_failed` means reuse has stopped working and every preflight is
being computed.

Set `ELSPETH_WEB__COMPOSER_VALIDATION_REUSE_ENABLED=false` to compute every
validation every time, as before this setting existed. The value is read once
when the Composer service is built; restart the service after changing it.

### Strict tool contracts (`ELSPETH_WEB__COMPOSER_STRICT_TOOLS`)

On routes that can carry it, the Composer can send its tool list with OpenAI
*strict* tool contracts (`"strict": true`), so the provider constrains the
model's tool arguments to each tool's schema. Where it does, a field the tool
treats as optional is sent as required and nullable, and the model's `null`
is read back as "omitted" before the tool's own argument rules run. Those
rules still decide whether a call is accepted. The setting chooses which
routes send `strict`:

| Value | Behaviour |
| --- | --- |
| `preferred` (default) | Only OpenRouter routes send `strict` (an `openrouter/` model on OpenRouter's own host, or an OpenAI-shaped model pointed at `https://openrouter.ai/...`). Custom endpoints, hosted OpenAI and Azure OpenAI send the same tool bytes as before this setting existed. Anthropic-family models never send `strict` on any setting. |
| `forward_to_endpoint` | As `preferred`, and also sends `strict` to custom OpenAI-compatible endpoints and OpenRouter proxies, to hosted OpenAI, and to Azure OpenAI when its api-version (`AZURE_API_VERSION`, else LiteLLM's default) is `preview`, `latest`, `v1` or dated `2024-08-01` or later. Use it only for gateways you have verified accept the `strict` key, or as the opt-in for hosted OpenAI and Azure. ELSPETH's own LLM compatibility gateway rejects any `strict` key, `false` included. |
| `off` | No route sends `strict`. Every route sends the tool bytes it sent before this setting existed. This is the remedy if a route rejects `strict`. |

`off` restores the tool bytes and turns off the `null`-to-omitted read-back.
It does not remove the `validation_errors` list that a Composer tool result
carries when a call breaks its tool's schema (the field, as a declared name
or a generic `field`/`item`/`index` token, and a fixed kind such as
`missing` or `out_of_bounds`, never the rejected value or an unexpected
key's name). That list does not depend on this setting.

The route is decided per Composer role from its model, its configured
endpoint, and the base-URL environment variables LiteLLM reads
(`OPENAI_BASE_URL`, `OPENAI_API_BASE`, `OPENROUTER_API_BASE`). If one of
those variables holds a base URL that cannot be parsed, that route sends the
tool bytes it sent before this setting existed, whatever the setting says.

Under `forward_to_endpoint`, hosted OpenAI (a bare model such as `gpt-5.5`
with no endpoint, which is the Azure Container Apps bicep default) and Azure
OpenAI routes with an api-version of at least `2024-08-01` send `strict`
straight to the provider, and no live endpoint has yet been shown to accept
it from ELSPETH. Check acceptance on the configured route before relying on
strict contracts. If the provider rejects them, use `preferred` or `off`.

### Pointing Composer at your own OpenAI-compatible endpoint

Configure each role independently to use an OpenAI-compatible Chat
Completions endpoint, such as the ELSPETH LLM compatibility gateway or a
local development server.

| Variable | Purpose |
| --- | --- |
| `ELSPETH_WEB__COMPOSER_ENDPOINT_BASE_URL` | Base URL for the **primary** Composer role, normally ending in `/v1`. |
| `ELSPETH_WEB__COMPOSER_ENDPOINT_API_KEY` | Bearer credential presented to that endpoint. |
| `ELSPETH_WEB__COMPOSER_ADVISOR_ENDPOINT_BASE_URL` | Base URL for the **advisor** role. |
| `ELSPETH_WEB__COMPOSER_ADVISOR_ENDPOINT_API_KEY` | Bearer credential presented to that endpoint. |

**Configure each endpoint and its credential together.** All four settings
are unset by default. For each role, supply both settings or leave both unset.
The endpoint key must be nonblank printable ASCII with no leading or trailing
spaces. For an `azure/` role with an explicit endpoint key, unset
`AZURE_OPENAI_AD_TOKEN` in the web process so the role has a single credential.

**Neither role inherits the other's endpoint.** The advisor is the
independent reviewer of the primary Composer's work, and the two-model
independence rule exists to keep their failure modes separate. An operator
may legitimately run the advisor direct against its provider while the
primary goes through a gateway, or the reverse. There is no shared default.

**Match the model prefix to the endpoint.** For an OpenAI-compatible
gateway, use `openai/<model>` in `ELSPETH_WEB__COMPOSER_MODEL` or
`ELSPETH_WEB__COMPOSER_ADVISOR_MODEL`. LiteLLM can select a different
provider from the endpoint when given a bare model name. ELSPETH
[checks both routes](#composer-models) and keeps the model names you supplied.

**URL rules.** The base URL must be HTTPS, carry no embedded user
information, and carry no query string or fragment. A path is allowed and
expected — `/v1` is the normal OpenAI-compatible mount point. HTTP is
permitted only for a **numeric** loopback address:

```bash
ELSPETH_WEB__COMPOSER_ENDPOINT_BASE_URL=https://gateway.internal.example.gov.au/v1
ELSPETH_WEB__COMPOSER_ENDPOINT_BASE_URL=http://127.0.0.1:8787/v1      # accepted
ELSPETH_WEB__COMPOSER_ENDPOINT_BASE_URL=http://[::1]:8787/v1          # accepted
ELSPETH_WEB__COMPOSER_ENDPOINT_BASE_URL=http://localhost:8787/v1      # REJECTED
```

`http://localhost` is rejected deliberately. The URL carries an operator
bearer credential in cleartext, and the name `localhost` is not proof that
the connection stays on the box: `/etc/hosts`, NSS, and container DNS can all
resolve it elsewhere. Only a literal `127.0.0.0/8` or `::1` address
establishes on-box egress, so only the numeric form is accepted.

The startup boot probe covers whichever endpoint is configured for each role,
so a misconfigured endpoint fails at startup rather than at a user's first
turn. **Not yet met in 0.8.22:** the probe sends no requests to these endpoints.

Before configuring either role this way, read
[Custom LLM Endpoints](#custom-llm-endpoints) — it sets out what ELSPETH can
and cannot tell you about an endpoint you chose.

### Operator LLM profiles (`ELSPETH_WEB__LLM_PROFILES`)

Web authors never choose a provider, model, endpoint, or credential for an
`llm` source or transform. The operator defines named **profiles**, and the web `llm`
node's public schema exposes exactly one selector: a required `profile`
field whose enum is the set of profile aliases usable by that signed-in
user. Every private binding (`provider`, `model`, `api_key`, `endpoint`,
`region_name`, `deployment_name`, ...) is rejected if authored directly, and
pipeline state and audit records store only the opaque alias.

`ELSPETH_WEB__LLM_PROFILES` is a JSON object mapping alias → profile
definition. Aliases start with a lowercase letter (lowercase letters/digits, words joined
with `-` or `_`).

| Field | Applies to | Notes |
| --- | --- | --- |
| `provider` | all | `bedrock`, `openrouter`, `azure` or `gateway` |
| `model` | all | Bedrock: LiteLLM `bedrock/<model-id>` form. Azure: must equal `deployment_name`. |
| `pricing_model` | all | Optional LiteLLM catalogue identity for cost calculation, separate from the routed deployment/model. Operator-owned; an authored node cannot override it. |
| `credential_scope` | all | `server` or `user`. Required for OpenRouter and Azure. Gateway requires `server`. Optional with `credential_ref` for Bedrock. |
| `credential_ref` | all | Uppercase secret name (for example `OPENROUTER_API_KEY`). Required for OpenRouter, Azure and gateway. Optional with `credential_scope` for Bedrock. |
| `base_url` | openrouter | Optional OpenAI-compatible API base URL. HTTPS is required except for an explicit loopback HTTP endpoint such as `http://127.0.0.1:8199/v1`. |
| `region_name` | bedrock | Optional; the ambient AWS region applies when omitted. Forbidden for other providers. |
| `endpoint` | azure, gateway | Required. Use a credential-free HTTPS URL for Azure. For gateway use the [versioned base URL](configuration.md#the-gateway-provider). |
| `deployment_name`, `api_version` | azure | Deployment name required, API version optional. |
| `contract_major`, `required_capabilities` | gateway | Both required. Set `contract_major` to `1` and list the [required capabilities](configuration.md#the-gateway-provider) without duplicates. |
| `timeout_seconds` | openrouter, gateway | Positive request timeout (default 60, max 300 seconds). |
| `max_tokens` | all | Optional completion-token cap from 1 to 131072. |
| `temperature` | all | Optional `0.0`–`2.0` number or `null`. An absent key or explicit `null` omits temperature in completion and runtime-preflight requests. Numbers are sent unchanged. Before 0.8.5, non-Azure providers implicitly sent `0.0`; set it explicitly to retain that request behavior where supported. Check [model and reasoning-mode compatibility](configuration.md#environment-configuration) before setting a value. |

Credential rules:

- **Bedrock profiles are keyless by default.** Leave `AWS_BEARER_TOKEN_BEDROCK`
  unset to use the AWS default credential chain, including the ECS task role.
  For a Bedrock API key, set `credential_scope` and `credential_ref` together.
  Setting only one fails startup. A profile carries a single reference.
  For a source or transform with an [explicit IAM pair](configuration.md#aws-bedrock-llm),
  validation refuses a nonempty `AWS_BEARER_TOKEN_BEDROCK`.
- **OpenRouter, Azure and gateway profiles are credentialed.** For Azure OpenAI,
  unset `AZURE_OPENAI_AD_TOKEN` when the profile supplies an API key. With
  `credential_scope: server`, the `credential_ref` name resolves as an
  environment variable of the web process; the name must appear in
  `ELSPETH_WEB__SERVER_SECRET_ALLOWLIST` (JSON array; default
  `OPENROUTER_API_KEY`, `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`,
  `AZURE_API_KEY`, `AWS_BEARER_TOKEN_BEDROCK`, `AWS_ACCESS_KEY_ID`,
  `AWS_SECRET_ACCESS_KEY`, `AWS_SESSION_TOKEN`), the variable must be set and
  non-empty, and `ELSPETH_FINGERPRINT_KEY` must be set because secret use is
  fingerprinted into the audit trail. With `credential_scope: user`, the
  reference resolves through the signed-in user's own uploaded secret store
  instead.
- **Server-only mode.** `ELSPETH_WEB__USER_SECRETS_ENABLED=false` (default
  `true`) disables user-scoped secrets end to end: `POST /api/secrets` and `DELETE
  /api/secrets/{name}` return 403 (`user_secrets_disabled`), previously stored user
  secrets are neither listed nor resolved and no longer shadow a server
  secret of the same name, the "API keys & secrets" panel renders read-only,
  and any profile with `credential_scope: user` becomes unusable. Only names
  in `ELSPETH_WEB__SERVER_SECRET_ALLOWLIST` remain available. Stored rows are
  left in place, so re-enabling restores them.

A profile whose credential cannot be resolved for a given user is unusable
for that user. When a user has no usable profile at all, the `llm` transform
is hidden from that user's discovery and authoring surfaces entirely;
CSV/JSON/text authoring is unaffected.

Example — one keyless Bedrock profile and two server-credentialed OpenRouter
profiles (collapse each value to a single line in an environment file):

```bash
ELSPETH_WEB__LLM_PROFILES='{
  "bedrock-haiku": {"provider": "bedrock", "model": "bedrock/anthropic.claude-3-haiku-20240307-v1:0", "region_name": "ap-southeast-2"},
  "sonnet": {"provider": "openrouter", "model": "anthropic/claude-sonnet-4.6", "credential_scope": "server", "credential_ref": "OPENROUTER_API_KEY"},
  "chaosllm": {"provider": "openrouter", "model": "chaosllm/fake-gpt-4", "base_url": "http://127.0.0.1:8199/v1", "credential_scope": "server", "credential_ref": "CHAOSLLM_API_KEY"}
}'
ELSPETH_WEB__DEFAULT_LLM_PROFILE=sonnet
```

For the local `chaosllm` profile, add `CHAOSLLM_API_KEY` to
`ELSPETH_WEB__SERVER_SECRET_ALLOWLIST` and set it in the web process.

Malformed values fail startup with sanitized errors: JSON fields report
"must be valid JSON object/array", and profile validation names the failing
field path without echoing the raw value.

### Default LLM profile and the tutorial launch contract

`ELSPETH_WEB__DEFAULT_LLM_PROFILE` names the deployment's **standard** profile
alias. That profile is the general-purpose one: it is listed first in the
`profile` enum authors see, it is the alias the Composer's worked examples use,
and the first-run tutorial's `llm` node runs on it.

**The relationship runs one way.** LLM authoring can use any usable profile.
The tutorial needs the standard profile. The tutorial does
not need — and should not have — a profile of its own. A dedicated alias called
something like `tutorial` is a mistake: the alias is visible to authors and lands
in the audit trail, so every unrelated pipeline ends up citing a tutorial-shaped
name for its model binding. Name profiles for the tier they provide
(`standard`, `fast`), and point this variable at the standard one.

- It must name a key of `ELSPETH_WEB__LLM_PROFILES`; the service refuses to
  start otherwise. **This is the way to break a working tutorial by accident:**
  renaming or removing a profile that this variable still points at turns a
  healthy deployment into one that will not boot — and the failure appears at the
  next restart, not at the moment of the edit. Change both together, and re-check
  `GET /api/system/status` afterwards.
- When unset, the first-run tutorial is disabled — the launch path returns a
  typed HTTP 409 (`tutorial_profile_unavailable`) — without hiding ordinary
  CSV/JSON/text authoring.
- The named alias is listed first in the `profile` enum that authors see, and it
  is the alias the Composer's worked examples use. That makes it the de-facto
  default for *all* authoring, not just the tutorial — another reason to point it
  at a general-purpose tier rather than a niche or experimental one.

The tutorial pipeline has a fixed shape: one `csv` or `json` source →
`web_scrape`, `llm`, and `field_mapper` transforms → one `json` sink. The
authenticated launch path re-checks the complete contract immediately before
creating a run and returns a typed HTTP 409 naming the first failure:

- the tutorial profile is configured and usable by the launching user;
- `transform:web_scrape`, `transform:llm`, and `transform:field_mapper` are
  all installed and available;
- when the prompt-shield / content-safety control modes are `required`, the
  selected implementations must be authorized, available, and able to cover
  the tutorial pipeline.

**Configuring the tutorial profile is not sufficient by itself.** After any
change to the policy variables, verify the tutorial rows in
`GET /api/system/status` before signing off a deployment.

### Interplay with the plugin allowlist

`ELSPETH_WEB__PLUGIN_ALLOWLIST` (JSON array of kind-qualified ids such as
`"transform:passthrough"`) authorizes *optional* plugins on top of the
required web core, which is always authorized:

- sources: `source:csv`, `source:json`, `source:llm`, `source:text`
- transforms: `transform:batch_experiment_compare`, `transform:batch_replicate`,
  `transform:batch_stats`, `transform:field_mapper`, `transform:file_inject`,
  `transform:line_explode`, `transform:llm`, `transform:reference_join`,
  `transform:report_assemble`, `transform:web_scrape`
- sinks: `sink:csv`, `sink:document`, `sink:json`, `sink:text`

Consequences:

- An empty or unset allowlist authorizes exactly the required core — it does
  **not** mean "allow every installed plugin". Any other installed plugin
  stays hidden from every web surface until listed.
- The tutorial transforms (`web_scrape`, `llm`, `field_mapper`) are part of
  the required core, so this release cannot lose them through the allowlist.
  Deployment templates should still list them explicitly next to the
  tutorial profile (as the AWS scenario module does) so the tutorial's
  dependency set stays visible in the deployment configuration.
- Listing a plugin that is not installed fails startup with a sanitized
  policy error.
- Authorization is not availability: `transform:llm` is always authorized,
  but it is *available* to a user only when at least one profile in
  `ELSPETH_WEB__LLM_PROFILES` is usable by that user. With no profiles
  configured, no user can author LLM nodes.

### Where each deployment sets these

**AWS ECS (Terraform scenario module).**
`deploy/aws-ecs/terraform/modules/scenario/locals.tf` renders the seven
protected plugin-policy variables (`ELSPETH_WEB__PLUGIN_ALLOWLIST`,
`ELSPETH_WEB__PLUGIN_PREFERENCES`, `ELSPETH_WEB__PLUGIN_CONTROL_MODES`,
`ELSPETH_WEB__LLM_PROFILES`, `ELSPETH_WEB__DEFAULT_LLM_PROFILE`, and the
two Bedrock Guardrail variables) plus `ELSPETH_WEB__COMPOSER_MODEL` and
`ELSPETH_WEB__COMPOSER_ADVISOR_MODEL` into the web task definition. Its
Bedrock deployments (scenarios A and B) require two distinct `bedrock/...` ids.
Scenario C uses gateway aliases and gateway profiles instead.
The Bedrock scenarios define two keyless profiles named
for the tier they provide — `standard` (the Composer model) and `fast` (the
Composer advisor model) — and point `ELSPETH_WEB__DEFAULT_LLM_PROFILE` at
`standard`, so the tutorial shares the ordinary general-purpose profile instead
of owning a dedicated one.

Those are defaults, not fixed values. Each of the seven is a module variable
(`plugin_allowlist`, `plugin_preferences`, `plugin_control_modes`,
`llm_profiles`, `default_llm_profile`, `prompt_guardrail`, `content_guardrail`),
forwarded from the scenario A and B roots and defaulting to null; an unset variable
renders exactly the policy above. Set them in your `scenario-*.tfvars` for scenario A or B — the
example files carry a commented block for each.

**The `bedrock:InvokeModel` grant follows `llm_profiles`.** It is derived from
the Composer pair *and* every model named in the configured profiles, so naming
a third model in a profile is sufficient on its own. Earlier versions derived
the grant from the Composer pair alone, which meant a third model passed web
startup validation and then failed at invoke time with `AccessDenied`; that trap
no longer exists.

Two failure modes that used to surface only after a service roll now fail at
`terraform plan`: a `default_llm_profile` naming no configured alias, and a
control set to `required` whose preferred implementation is missing from the
allowlist (or absent entirely).

All Bedrock access flows through the ECS task role, and no `OPENROUTER_API_KEY`
secret is wired when both Composer models are Bedrock. See the
[AWS ECS deployment runbook](../runbooks/aws-ecs-deployment.md) ("Web plugin
policy rollout") and the
[Bedrock model-selection runbook](../runbooks/aws-ecs-bedrock-opus-sonnet.md).

**Plain environment file (systemd / staging).** Set the same variables in
the service's environment file (the Linux runbook installs
`deploy/linux-systemd/elspeth-web.env.example` as
`/etc/elspeth/elspeth-web.env`), each JSON value on a single line, then
restart the web service. The example file carries the LLM variables as a
commented block — uncomment and set them. A typical OpenRouter-backed deployment
sets `ELSPETH_WEB__COMPOSER_MODEL` and `ELSPETH_WEB__COMPOSER_ADVISOR_MODEL`
(`openrouter/...` ids), `OPENROUTER_API_KEY`, `ELSPETH_WEB__LLM_PROFILES`
(a server-scoped OpenRouter profile referencing `OPENROUTER_API_KEY`), and
`ELSPETH_WEB__DEFAULT_LLM_PROFILE` together, alongside
`ELSPETH_FINGERPRINT_KEY` so server-scoped credentials resolve. Configure
both [authoring prompt guards](composer-prompt-guard.md) as well. See the
[Ansible Ubuntu deployment runbook](../runbooks/ansible-ubuntu-deployment.md).

---

## Custom LLM Endpoints

ELSPETH speaks the OpenAI Chat Completions shape, so it can be pointed at any
endpoint that speaks it too. There are two configuration paths, and they are
not competing options: one is the minimum configuration, the other adds
startup checking that the minimum cannot provide.

### The simple path: a base URL and a bearer

No ELSPETH code knows anything about the endpoint. You supply the address and
the credential, and the ordinary provider does the rest.

**Pipeline (CLI and batch).** The `llm`
transform's OpenRouter provider already takes a `base_url`. Set it, with the
matching `api_key`, and the transform talks to your endpoint instead of
OpenRouter. For web pipelines, set `base_url` in the operator profile
and select the profile in the pipeline. See
[Configuration Reference → Custom OpenAI-compatible endpoints](configuration.md#custom-openai-compatible-endpoints).

**Composer.** Use the four `ELSPETH_WEB__COMPOSER_*ENDPOINT_*` settings
documented in
[Pointing Composer at your own OpenAI-compatible endpoint](#pointing-composer-at-your-own-openai-compatible-endpoint).

Use this path when the endpoint is one you already operate and trust, when
you want the smallest possible configuration, or when you are developing
against a local mock. What it does not give you: nothing verifies at startup
that the endpoint can do what your pipeline will ask of it. A pipeline that
requests a JSON Schema response format from an endpoint that cannot produce
one discovers that per row, as rows fail. Errors arrive as whatever the
endpoint returns, classified by HTTP status.

### The richer path: the `gateway` pipeline provider

The `llm` transform also has a `gateway` provider, which targets the ELSPETH
LLM compatibility gateway specifically (see
[Configuration Reference → The `gateway` provider](configuration.md#the-gateway-provider)).
It buys two things base-URL pointing cannot:

- **Startup capability preflight.** The provider reads the gateway's
  `/readyz` document and checks the contract major version, the adapter
  identity, the model alias, and every capability the profile declares in
  `required_capabilities` (from the closed set `text`, `tools`,
  `json_object`, `json_schema`, `seed`, `usage`). It then runs one bounded
  real completion, because a readiness document alone is not health. An
  adapter that cannot do JSON Schema fails the run at boot, rather than on
  row 4,000.
- **Exact error codes.** The gateway returns a stable error envelope with a
  defined code (`invalid_request`, `contract_mismatch`, `model_not_allowed`,
  `capability_unsupported`, `upstream_unauthorized`, and the rest), and
  ELSPETH maps each code to a definite retryable or non-retryable decision
  instead of inferring intent from an HTTP status.

Use this path when the endpoint is an ELSPETH compatibility gateway —
including the sidecar in AWS Terraform Scenario C — and when a run is long
enough or costly enough that finding a capability gap at boot rather than
mid-run matters.

The Composer has no `gateway` provider path and does not need one: a gateway
is a plain OpenAI-compatible endpoint, so the Composer settings above reach
it. The Composer therefore gets the simple path's properties, not the
preflight.

### What ELSPETH can and cannot tell you about the endpoint you chose

**ELSPETH is not separate from the model you put behind it.** The pipeline,
the validation, and the audit trail are apparatus *around* a model. They make
what the model did reviewable, explainable, and reproducible. They do not
make it correct. ELSPETH's guarantees are about faithful recording and
reproduction, not about the quality or honesty of the thing being recorded.
A pipeline is only as trustworthy as its weakest link, and the endpoint is a
link the operator chooses.

That is the reason this affordance is documented rather than hidden. Pointing
ELSPETH at an endpoint you control is a legitimate and supported deployment.
Pointing it at an endpoint you have not assured moves a load-bearing part of
the system outside the boundary the rest of ELSPETH defends.

Concretely, an endpoint between ELSPETH and a model can:

- serve a cheaper or smaller model than the one requested;
- truncate, drop, or reorder tool calls, so the pipeline acts on a partial
  instruction set;
- return a well-formed, schema-valid response whose content is fabricated;
- log or retain prompts and completions that the operator believed were
  private, or use them for training;
- degrade quietly under load — longer, shallower, or more repetitive answers
  with no error and no signal.

#### What ELSPETH does detect

**The model that answered is recorded as reported, and is never backfilled
from the request.** On the pipeline path, a response whose `model` field is
missing, non-string, or blank is rejected at the external boundary as
malformed rather than defaulted to the requested model; the value that
survives is what reaches the row's audit metadata. On the Composer path,
every call record carries `model_requested` and `model_returned` as two
separate fields, and `model_returned` is recorded as absent when the endpoint
reported nothing. A substitution is therefore visible in the audit trail by
comparing the two. It is not *prevented*, and an endpoint that substitutes
the model **and** reports the requested name is not detectable from the
response.

**Token usage is recorded as unavailable, never invented.** When an endpoint
omits or malforms usage data, the counts are recorded as unknown rather than
as zero, on both paths. A run whose costs cannot be accounted for says so.

**Finish reasons are not silently normalised to `stop`.** On the pipeline
path, a recognised finish reason is recorded as itself and an unrecognised
one is preserved verbatim, so a truncation or filter signal from the endpoint
cannot arrive at review looking like a clean completion. The Composer call
record stores `finish_reason` when supplied.

**Each finished call is recorded with request and response hashes.** An
admitted HTTP or LLM request with status `sent` may have reached its provider.
Its outcome and usage remain unknown until settlement. See the
[call recording guarantee](../release/guarantees.md#41-call-recording) for scope.
Each audited call row carries a stable hash of the request payload and, on
success, of the response payload, so a specific answer can be correlated back
to the exact request that produced it. Composer calls hash the message history and the
tool specification on the same basis.

#### What ELSPETH does not detect

- **Content fidelity.** Nothing checks that the text is true, complete, or
  responsive to the prompt. Schema validation confirms shape, not substance.
- **Upstream retention or training use.** What an endpoint does with a prompt
  after answering is invisible from the response. This is a contractual and
  assurance question about the endpoint, and it cannot be answered from
  inside ELSPETH.
- **Silent quality degradation.** A slow drift toward worse answers, with no
  error, no changed model identity, and no changed finish reason, produces a
  clean audit trail.

The audit trail will faithfully record a bad answer as a bad answer. It
cannot tell you the answer was bad.

---

## AWS Service Variables

### Web control selection (prompt shield and content safety)

These four variables decide which safety controls the web surface offers, how
strictly it enforces them, and which operator-owned Guardrail each control
binds to. They are part of the same protected plugin-policy assignment as the
LLM variables above, and the process policy is frozen at startup — restart the
web service after changing any of them.

| Variable | Purpose |
|----------|---------|
| `ELSPETH_WEB__PLUGIN_PREFERENCES` | Ordered implementation choice per capability, e.g. `{"prompt_shield":["transform:aws_bedrock_prompt_shield"]}` |
| `ELSPETH_WEB__PLUGIN_CONTROL_MODES` | `required` or `recommend` per capability |
| `ELSPETH_WEB__BEDROCK_GUARDRAIL_PROFILES` | Operator-owned Guardrail bindings, each with `alias`, `plugin`, `guardrail_identifier`, `guardrail_version`, `region` |
| `ELSPETH_WEB__BEDROCK_GUARDRAIL_DEFAULT_PROFILES` | Which alias each control plugin uses by default |

`required` is the consequential setting. Under `required`, a web-authored
pipeline is rejected unless every LLM node is covered: the prompt shield must
stand directly before the node, and content safety must stand directly after
**every** one of its output streams, apart from the documented transparent
routing steps. Authors cannot opt out, and the planner wires the controls rather
than recommending them. Under `recommend` the control is advisory and an uncovered
LLM node is allowed.

Guardrail profiles keep the same operator/author separation as LLM profiles.
Web authors select only an opaque `profile` alias, row `fields`, `schema`, and —
for content safety — `source`. The Guardrail identifier, immutable numeric
version, and region are operator-owned and lowered only for validation and
execution, so an author can never read or forge them. Credentials come from the
AWS default SDK chain; grant Bedrock permissions to the task role and never put
access keys or custom endpoints in profile or pipeline configuration.

**On AWS ECS with Bedrock the Terraform module creates both Guardrails; do not hand-author
their identifiers.** `deploy/aws-ecs/terraform/modules/scenario` declares an
`aws_bedrock_guardrail` per control, versions it, and renders the resulting
identifier and version into `ELSPETH_WEB__BEDROCK_GUARDRAIL_PROFILES` under the
aliases `prompt-approved` and `content-approved`. An identifier written by hand
into a tfvars file would name a Guardrail the module does not own. Configure the
*content policy* instead, via the `prompt_guardrail` and `content_guardrail`
variables:

| Guardrail | Default filters | Strengths |
|---|---|---|
| prompt shield (screens model **input**) | `PROMPT_ATTACK` | `input_strength = HIGH`, `output_strength = NONE` |
| content safety (screens model **output**) | `HATE`, `INSULTS`, `MISCONDUCT`, `SEXUAL`, `VIOLENCE` | `input_strength = NONE`, `output_strength = HIGH` |

The asymmetry is the design: a prompt shield that screened output, or a content
filter that screened input, would guard the wrong side of the model. Setting
either variable replaces that Guardrail's whole filter list, and strengths are
validated at `terraform plan` against `NONE`/`LOW`/`MEDIUM`/`HIGH`. Only content
filters are configurable today — denied-topic, PII, word, and
contextual-grounding policies each need their own block and are not yet exposed.

The other five policy variables are configurable the same way
(`plugin_allowlist`, `plugin_preferences`, `plugin_control_modes`,
`llm_profiles`, `default_llm_profile`). Leaving any of them unset reproduces the
module's shipped default exactly, and
`deploy/aws-ecs/terraform/examples/scenario-a.tfvars.example` carries a
commented block for each.

See [configuration.md](configuration.md#environment-configuration) for a
complete worked example, and the plugin's YAML options under
[AWS Bedrock Guardrail shields](configuration.md#aws-bedrock-guardrail-shields).

### Amazon Textract

On the CLI and YAML authoring surface the `aws_textract_document_analysis`
transform has **no environment variables**. It is user-configurable per node
(region, the row fields carrying the S3 bucket and key, and the requested
feature types), and it authenticates through the ordinary AWS credential
chain — the ECS task role in a container deployment.

The web surface is profiled instead. `ELSPETH_WEB__AWS_TEXTRACT_PROFILES` is a
JSON array of operator-owned document profiles, each carrying exactly `alias`,
`bucket` and optionally `key_prefix`. Under a profile a web author selects an opaque
`profile` alias plus the ordinary per-node author options; `bucket`,
`key_prefix`, and `region` are operator-owned bindings lowered only for
execution, so rows carry relative object keys rather than bucket names. The
region is not per-node here — it comes from `AWS_REGION` or `AWS_DEFAULT_REGION` (both must agree), and
`ELSPETH_WEB__DEPLOYMENT_AWS_REGION` is rejected at startup as reserved.

Two other things gate it:

- **The allowlist.** It is not part of the required web core, so
  `ELSPETH_WEB__PLUGIN_ALLOWLIST` must include
  `"transform:aws_textract_document_analysis"` before any web surface offers it.
- **IAM, in both places.** The task role needs
  `textract:StartDocumentAnalysis` and `textract:GetDocumentAnalysis`, **and
  the permissions boundary attached to that role must allow the same two
  actions** — a role can never hold a permission its boundary denies, so
  granting only the role policy still fails. The AWS ECS scenario module
  carries the statement in both roots (`modules/scenario` for the task role,
  `bootstrap` for the boundary). Without either half the pipeline composes and
  validates cleanly and then fails at run time with `AccessDenied`, because
  authorization is not checked until the job is submitted.

See [AWS Textract document analysis](configuration.md#aws-textract-document-analysis)
for the plugin options, the output-field choices, and why extracted document
text must be treated as untrusted content.

### AWS credentials

AWS-backed plugins (`aws_s3` source and sink, the two Bedrock Guardrail
controls, Textract, and the `llm` transform with `provider: bedrock`) resolve
credentials by default through the standard AWS SDK chain rather than ELSPETH-specific
variables. In a container deployment that means the task role; locally it means
whatever `AWS_PROFILE` / `AWS_REGION` and the usual `AWS_*` variables resolve
to. Do not place access keys in plugin options.

### Azure AI Search

On the CLI and YAML authoring surface the `azure_ai_search` transform (Azure
RAG retrieval) has **no environment variables**: `endpoint`, `index` and either
`api_key` or `use_managed_identity` (with `client_id` for a user-assigned
identity) are node options.

The web surface is profile-only. `ELSPETH_WEB__AZURE_SEARCH_PROFILES` is a JSON
array of operator-owned search-service profiles. Each entry carries:

| Field | Required | Meaning |
| --- | --- | --- |
| `alias` | yes | the opaque name a web author selects as `profile`; unique across the array |
| `endpoint` | yes | `https://<service>.search.windows.net`; never authored or offered on the authoring surface. It is not a secret: recorded search calls and authentication-failure messages name it |
| `auth` | yes | `managed_identity` or `api_key` |
| `client_id` | no | user-assigned identity client id; only with `managed_identity` |
| `credential_ref` | with `api_key` | name of the server-scoped secret holding the query key; refused with `managed_identity` |
| `indexes` | yes | a non-empty array of index names web authors may query, or the string `"any"` |
| `api_version` | no | overrides the transform's default REST API version |

`indexes` has no default. Pinning is the safe form; `"any"` opens every index
on the service to every web author and has to be written out to take effect.
Unknown fields, an empty `indexes` array and a binding the transform itself
would refuse (a non-HTTPS endpoint, for example) fail web start-up, and the
error names the failing field without echoing its value.

Under a profile a web author writes `profile: <alias>`, an `index` the profile
admits, and the ordinary retrieval options. `endpoint`, `api_key`,
`use_managed_identity`, `client_id` and `api_version` are operator-owned
bindings lowered only for execution and are refused in a web-authored pipeline.
An `api_key` profile injects its server secret itself, so it needs no
`ELSPETH_WEB__SECRET_WIRING_ALLOWLIST` rule. The secret still has to resolve:
`credential_ref` must be listed in `ELSPETH_WEB__SERVER_SECRET_ALLOWLIST`, the
variable it names must be set, and `ELSPETH_FINGERPRINT_KEY` must be present.
None of these is checked at start-up; a profile whose secret does not resolve
simply reads as unavailable.

Two other things gate it:

- **The allowlist.** `ELSPETH_WEB__PLUGIN_ALLOWLIST` must include
  `"transform:azure_ai_search"`. With the plugin allowed and no usable profile,
  the web surfaces report it as unavailable rather than offering raw options.
- **The role.** A managed-identity profile needs `Search Index Data Reader` on
  the search service and role-based access enabled there; see
  [the Container Apps runbook](../runbooks/azure-container-apps-cold-install.md#10-optional-grant-azure-ai-search-access-for-rag-retrieval).

---

## Azure Service Variables

These are example names. Reference each as `${NAME}` in the CLI plugin option.
Set service endpoints explicitly in `options.endpoint` where required.

### Azure Content Safety

| Variable | Purpose |
|----------|---------|
| `AZURE_CONTENT_SAFETY_KEY` | API key for Azure Content Safety |
| `AZURE_CONTENT_SAFETY_ENDPOINT` | Content Safety resource endpoint URL |

Used by the `azure_content_safety` transform plugin.

### Azure Prompt Shield

| Variable | Purpose |
|----------|---------|
| `AZURE_PROMPT_SHIELD_KEY` | API key for Azure Prompt Shield |
| `AZURE_PROMPT_SHIELD_ENDPOINT` | Prompt Shield resource endpoint URL |

Used by the `azure_prompt_shield` transform plugin.

### Azure Document Intelligence

| Variable | Purpose |
|----------|---------|
| `AZURE_DOCUMENT_INTELLIGENCE_KEY` | API key for Azure AI Document Intelligence |

For `azure_document_intelligence`, set `options.api_key` to
`${AZURE_DOCUMENT_INTELLIGENCE_KEY}` and supply the resource URL explicitly
in `options.endpoint`.

### Azure Content Understanding

| Variable | Purpose |
|----------|---------|
| `AZURE_CONTENT_UNDERSTANDING_KEY` | API key for the Azure AI Foundry / AI Services resource that hosts Content Understanding |

For `azure_content_understanding`, set `options.api_key` to
`${AZURE_CONTENT_UNDERSTANDING_KEY}` and supply the resource URL explicitly
in `options.endpoint`.

### Azure Blob Storage

| Variable | Purpose |
|----------|---------|
| `AZURE_STORAGE_CONNECTION_STRING` | Connection string for Azure Blob Storage |

Used by `azure_blob` source and sink plugins.

---

## Telemetry Variables

### OpenTelemetry (OTLP)

| Variable | Purpose |
|----------|---------|
| `OTEL_ENDPOINT` | Example variable for the required `options.endpoint` in YAML (`${OTEL_ENDPOINT}`) |
| `OTEL_TOKEN` | Example token referenced in `options.headers.authorization` (sensitive) |

### Azure Application Insights

| Variable | Purpose |
|----------|---------|
| `APPLICATIONINSIGHTS_CONNECTION_STRING` | Reference in `options.connection_string` for the Azure Monitor exporter (sensitive) |

### Datadog

| Variable | Purpose |
|----------|---------|
| `DD_API_KEY` | Datadog API key for Datadog Agent deployment (not read by ELSPETH Datadog exporter options) |

---

## Secret Field Detection

ELSPETH automatically detects and fingerprints fields containing secrets based on naming patterns:

**Exact matches include:**
- `api_key`
- `token`
- `password`
- `secret`
- `credential`

**Suffix patterns:**
- `*_secret`
- `*_key`
- `*_token`
- `*_password`
- `*_credential`
- `*_connection_string`

Matching ignores case and treats hyphens like underscores. `data_key` and
`alternate_key` are structural exceptions. With `ELSPETH_FINGERPRINT_KEY`
set, matching string values are fingerprinted before audit storage.

---

## Example .env File

Create a `.env` file in the folder you start `elspeth` from:

```bash
# .env - ELSPETH environment configuration

# =====================================================================
# ELSPETH Security Settings
# =====================================================================

# Every value below is deliberately fake. Replace it from an approved secret
# store and keep this file untracked.

# Use a fingerprint key in development and production. Generate 32 random bytes
# and keep the resulting value stable for audit correlation.
ELSPETH_FINGERPRINT_KEY=fake_fingerprint_key_for_docs_only

# Example signing key for audit exports. The export's signing_secret_ref must
# name this variable; deployments requiring authentication also set
# authentication_policy: required and signing_mode: hmac_sha256.
ELSPETH_SIGNING_KEY=fake_signing_key_for_docs_only

# =====================================================================
# LLM API Keys
# =====================================================================

# OpenRouter (for llm transform with provider: openrouter)
OPENROUTER_API_KEY=fake_openrouter_key_for_docs_only

# Azure OpenAI (for llm (provider: azure) transforms)
AZURE_OPENAI_API_KEY=fake_azure_openai_key_for_docs_only
AZURE_OPENAI_ENDPOINT=https://example-resource.openai.azure.com

# =====================================================================
# Azure Content Safety Services
# =====================================================================

# Azure Content Safety (for azure_content_safety transform)
AZURE_CONTENT_SAFETY_KEY=fake_content_safety_key_for_docs_only
AZURE_CONTENT_SAFETY_ENDPOINT=https://example-resource.cognitiveservices.azure.com

# Azure Prompt Shield (for azure_prompt_shield transform)
AZURE_PROMPT_SHIELD_KEY=fake_prompt_shield_key_for_docs_only
AZURE_PROMPT_SHIELD_ENDPOINT=https://example-resource.cognitiveservices.azure.com

# Azure Document Intelligence (for azure_document_intelligence transform)
AZURE_DOCUMENT_INTELLIGENCE_KEY=fake_document_intelligence_key_for_docs_only

# Azure Content Understanding (for azure_content_understanding transform)
AZURE_CONTENT_UNDERSTANDING_KEY=fake_content_understanding_key_for_docs_only

# =====================================================================
# Azure Storage
# =====================================================================

# Azure Blob Storage (for azure_blob source/sink)
AZURE_STORAGE_CONNECTION_STRING=fake_azure_storage_connection_string_for_docs_only

# =====================================================================
# Web Composer Local Registration
# =====================================================================

# Set to closed for managed deployments, or email_verified when an operator or
# mailer will deliver links from data/email-verifications.jsonl.
ELSPETH_WEB__REGISTRATION_MODE=closed
# Required for non-local email_verified deployments.
# ELSPETH_WEB__PUBLIC_BASE_URL=https://elspeth.example.gov.au

# =====================================================================
# Telemetry (secrets only)
# =====================================================================

# OTLP auth token (optional; required if your OTLP endpoint enforces auth)
OTEL_TOKEN=fake_otel_token_for_docs_only

# Azure Application Insights connection string
APPLICATIONINSIGHTS_CONNECTION_STRING=fake_application_insights_connection_string_for_docs_only

# Datadog API key (optional if using local agent)
DD_API_KEY=fake_datadog_api_key_for_docs_only
```

---

## Security Best Practices

### 1. Never commit .env to version control

Add to `.gitignore`:

```gitignore
.env
.env.local
.env.*.local
```

### 2. Use different keys per environment

Follow the [fingerprint key setup](#elspeth_fingerprint_key) once for each environment.

### 3. Keep production keys stable

The fingerprint key affects how secrets appear in audit trails. Changing it mid-pipeline means you can't correlate which API key was used across runs.

### 4. Rotate API keys, not fingerprint keys

When you rotate an LLM provider API key, the new key gets a new fingerprint automatically. The `ELSPETH_FINGERPRINT_KEY` should remain stable to maintain audit consistency.

Finish or abandon interrupted fingerprinted runs before you change either: such
a run is resumed with the password and the key that it started with.

---

## Skipping .env Loading

In CI/CD or containerized environments where secrets are injected externally:

```bash
# Skip .env loading entirely
elspeth --no-dotenv run -s settings.yaml --execute
```

This is useful when:
- Secrets are injected via CI/CD environment variables
- Running in Kubernetes with secrets mounted
- Using Docker with `-e` flags

---

## Docker and CI/CD

When running ELSPETH in containers, pass environment variables directly:

```bash
docker run --rm \
  -e ELSPETH_FINGERPRINT_KEY="${ELSPETH_FINGERPRINT_KEY}" \
  -e OPENROUTER_API_KEY="${OPENROUTER_API_KEY}" \
  -e ELSPETH_LANDSCAPE__URL="sqlite:////app/data/audit.db" \
  -e ELSPETH_PAYLOAD_STORE__BASE_PATH=/app/data/payloads \
  -v elspeth-data:/app/data \
  -v $(pwd)/config:/app/config:ro \
  ghcr.io/dta-au/elspeth:${IMAGE_TAG:?set IMAGE_TAG to an exact published tag} \
  run --settings /app/config/pipeline.yaml --execute
```

For docker-compose:

```yaml
services:
  elspeth:
    image: ghcr.io/dta-au/elspeth:${IMAGE_TAG:?set an immutable sha-* or v* tag}
    environment:
      - ELSPETH_FINGERPRINT_KEY=${ELSPETH_FINGERPRINT_KEY}
      - OPENROUTER_API_KEY=${OPENROUTER_API_KEY}
      - ELSPETH_LANDSCAPE__URL=sqlite:////app/data/audit.db
      - ELSPETH_PAYLOAD_STORE__BASE_PATH=/app/data/payloads
    command: ["run", "--settings", "/app/config/pipeline.yaml", "--execute"]
    volumes:
      - ./config:/app/config:ro
      - elspeth-data:/app/data
volumes:
  elspeth-data: {}
```

See the [Docker Deployment Guide](../guides/docker.md) for complete container usage instructions.

---

## See Also

- [Configuration Reference](configuration.md) - Complete pipeline configuration options
- [Docker Deployment Guide](../guides/docker.md) - Container deployment
- [User Manual](../guides/user-manual.md) - Day-to-day CLI usage
