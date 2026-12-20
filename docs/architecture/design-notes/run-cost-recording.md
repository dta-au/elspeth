# Run cost recording: "how much was that run"

Status: design only, for the next schema step. No code, schema or tests change
with this note. Building it waits until that schema step opens. Two points
must be settled before building (section 13).

Citations are `file:line` at the 0.8.20 base this note was written against.
Labels: **READ** means checked in the source. **INFERRED** means reasoned and not
yet confirmed. "(paraphrase)" marks a reading of the maintainer's intent, not his words.

## 1. Intent

The maintainer's words:

- 2026-12-01: "do we have concrete ways of documenting the costs and surfacing
  them back to the engine/row? This is the replacement for the cost estimation
  system, a 'how much was that run' system"
- 2026-12-01: "what we want row each row is a concrete 'this is how much that
  cost, broken down by all nodes that reported back (no need for breakdown
  inside that node right now but the more fidelity the less we'll ahve to come
  back to add it later)"
- 2026-12-01: "the pre-run estimate is removed entirely, we only control about
  30% of the overall costs so pretending we could give an estimate was silly"
- 2026-11-30: "stored cost as well, we should bea ble to get that from the
  gateway or report what we did get and what we didn't"
- 2026-11-28: "a way for any transform to expose cost data" and "this shoudl
  probably be a general interface, not just LLMs"

In short (paraphrase): after a run, every row has a concrete cost, broken
down by each node that reported. Every figure says how much of the spend it
covers. A gap is a stated gap, never a zero. Recorded cost after the run is
the only cost system; nothing is estimated before a run.

### Goals

- A per-call cost record stored in the Landscape. The record says who reported
  the cost, in what unit and currency, and where the figure came from.
- One typed interface that any plugin making an external call uses to report
  usage and cost: LLM, content safety, prompt shield, document analysis,
  search, and web or blob fetch.
- Roll-ups per row (by node), per node and per run, derived from the call
  records.
- Honest coverage on every surface, for example "money known for 3 of 12
  spending nodes; 412 of 430 billable calls priced".

### Non-goals

- Any figure before a run. The pre-run estimate goes (section 9).
- Cost broken down inside a node: by query, by prompt part, or by field. The
  per-call fidelity kept here leaves room to add that later.
- Billing reconciliation, budgets, quotas or enforcement. This is a record,
  not a control.
- The composer's own model spend. It is a separate system with its own audit
  record.

### Anti-goals (it fails even if it works)

- A missing cost shown or summed as 0.
- A billable call that drops out of the total and the coverage count without
  a stated gap.
- A figure presented as "the run cost", a total or a bill. It is recorded
  external-service spend, and it is a floor.
- A price invented for a service the system has no price table for.
- Money stored twice (once per call and again per row), so that the two
  copies can drift.

## 2. What exists today (READ)

- **`calls` table** (`src/elspeth/core/landscape/schema.py:2387-2444`). Each
  external call has exactly one parent: a node state (transforms) or an
  operation (`:2435-2438`). Four nullable token columns hold
  `prompt_tokens`, `completion_tokens`, `cached_prompt_tokens` and
  `reasoning_tokens`. The comment at `:2421` reads "Missing provider usage is
  unknown, never zero". There is **no cost column**.
- **Two writers insert `calls` rows** (a search for `calls_table.insert`):
  the `record_call` / `record_operation_call` funnel
  (`core/landscape/execution/calls.py:357`), and the sink-effect lifecycle,
  which inserts the row for a sink's external effect itself
  (`core/landscape/execution/sink_effect_lifecycle.py:1087-1117`, called on
  the returned path and the response-lost path).
- **Calls refused by a fence.** When a run loses its scheduler lease or its
  membership after a call was made, the call row is refused and a refusal
  event is the call's only durable record
  (`core/landscape/execution/calls.py:738-745`). Operation calls are also
  refused on leader loss (`calls.py:897-911`, `:971-983`). The refusal record
  carries token usage but no cost and no cache counts
  (`core/landscape/run_coordination_repository.py:300-332`). It is written
  into a `fence_refusal` event whose context is a flat mapping of scalars
  (`:351-367`, `:838`). The leader and membership fences write a second
  `fence_refusal` event of their own, without `refused_call` (`:755-770`,
  `:786-791`). The write is best effort: on a database fault only a log line
  remains (`:829-832`).
- **Calls recorded but never sent.** A rate-limiter refusal writes an `HTTP`
  call row with `request_sent=False` (`plugins/infrastructure/clients/http.py:250-257`,
  `contracts/call_data.py:755-770`); the Textract client does the same
  (`plugins/transforms/aws/textract_client.py:107`).
- **Cost exists only in the payload.** LLM calls already compute
  `provider_cost` with a provenance tag (`contracts/composer_llm_audit.py:53-63`):
  `not_available`, `response_usage.cost` (the provider or gateway reported
  it), `_hidden_params.response_cost` (the client library reported it), or
  `litellm.cost_per_token` (computed from a price table). The extraction is
  `core/llm_pricing.py:286`. For pipeline LLM calls the value is carried in
  `contracts/call_data.py` (`LLMCallResponse` / `LLMCallError`, about
  `:229-300`) and serialised into the response payload. That payload is
  optional retained evidence, not a queryable column. Every producer returns
  a float (`contracts/call_data.py:237`, `core/llm_pricing.py:758-770`).
- **Usage units for non-LLM services are not stored as data.** Guardrails
  report up to nine unit kinds (`plugins/transforms/aws/guardrails_client.py:41-53`).
  These are parsed into a typed value but land only in the retained payload.
- **Attribution paths:**
  - Node states are per token, with `attempt` (`schema.py:1593`), so retries
    are separate states. `attempt` includes the resume offset
    (`engine/executors/transform.py:913`, `engine/processor.py:2420`).
  - Tokens carry `row_id` (`:879`). Fork and expand children inherit it
    (`engine/tokens.py:339`, `:639`).
  - An aggregation in transform output mode emits its output rows as expand
    children of **one** member token, so they take that member's `row_id`
    (`engine/processor.py:1890-1902`, `:1936-1944`; `engine/tokens.py:639`).
    In passthrough mode each member keeps its own token.
  - A batch's flush node state belongs to its first buffered member token
    (`engine/executors/aggregation.py:404`, `:852-860`).
    `batches.aggregation_state_id` (`schema.py:2562-2589`) is written only
    when the batch completes (`core/landscape/execution/batches.py:355-366`).
    Batch retries are new batches linked by `retry_of_batch_id`
    (`batches.py:506-572`).
- **Operations are not only sources and sinks.** `operations.operation_type`
  admits `runtime_preflight` (`schema.py:2350`). The gateway's preflight makes
  a real, bounded completion under a transform node's operation
  (`plugins/transforms/llm/providers/gateway.py:871-879`, `:925-934`).
- **Surfaces that already read the token columns:** the exporter
  (`core/landscape/exporter.py:878`, `:1228`) and the web token view
  (`web/execution/service.py:1066-1074`).
- **Which plugins spend money:**
  - 12 of the 41 registered transforms call a metered or external service.
    The count was enumerated from the live plugin registry. They are `llm`,
    `azure_ai_search`, `azure_content_safety`, `azure_prompt_shield`,
    `azure_document_intelligence`, `azure_content_understanding`,
    `aws_bedrock_prompt_shield`, `aws_bedrock_content_safety`,
    `aws_textract_document_analysis`, `aws_textract_inline_analysis`,
    `web_scrape` and `blob_fetch`. None of them is batch-aware (the only
    batch-aware transforms are the `batch_*` plugins and `report_assemble`).
  - Some sources and sinks spend money too: the `llm` source, the cloud
    storage sources and sinks, and the Dataverse and Power Automate
    connectors. The `database` sink writes to an operator's own database.

## 3. Approaches

**A. Cost columns on `calls`.** Add an amount, a currency and a source beside
the token columns. This is the smallest change and is easy to query. It fails
on usage: one guardrail call reports several unit kinds, and document analysis
meters per feature (INFERRED, from vendor metering). One call therefore needs
many quantities, and columns cannot hold that without a free-form blob.

**B. A usage-line table plus a per-call cost verdict (chosen).** A new
`call_usage` table holds one row per measure per call. `calls` gains a small,
closed set of cost columns.
- Provider-reported money is a per-call total, so it sits on the call.
  Splitting it across usage lines would invent a breakdown nobody reported.
- Usage has many values, so it gets lines.
- Every roll-up is a query, so nothing is stored twice.

**C. A per-state cost summary.** The engine writes one summed row per node
state. It is cheap to read, but:
- It is a second, derived truth beside the calls.
- It loses the per-call fidelity the maintainer asked to keep.
- Sources and sinks would need a twin table, because calls have a
  state-or-operation parent.

**Chosen: B.** It is the only shape that holds multi-unit usage without a
free-form blob, keeps money where the provider reported it, and derives every
total from one source of truth.

## 4. The record

### 4.1 Usage lines (`call_usage`, new table)

One row per measure per call: `call_id`, `line_index`, `unit`, `meter`,
`quantity`, `quantity_source`.

- `unit`: a closed enum. Examples: `PAGES`, `TEXT_RECORDS`, `POLICY_UNITS`,
  `QUERIES`, `REQUESTS`, `IMAGES`, `BYTES_IN`, `BYTES_OUT`,
  `CACHE_WRITE_TOKENS`, `CACHE_READ_TOKENS`.
- `meter`: a closed enum naming which meter of the service the quantity
  belongs to, for example a guardrail policy kind or a document-analysis
  feature. It is never free text.
- `quantity`: a non-negative integer. A missing line means unknown. A line
  with 0 means the service reported zero.
- `quantity_source`: `PROVIDER_REPORTED`; `MEASURED_FROM_REQUEST` (we
  counted the pages or bytes we sent); or `MEASURED_FROM_RESPONSE` (the
  client counted what came back, such as bytes received or the attempts an
  SDK made).

The four existing token columns stay authoritative for tokens. The exporter
and the web token view already read them. Usage lines carry only measures that
have no column.

The cache-write and cache-read counts become lines; today they live only in
the payload (`schema.py:2421-2422`). They already arrive in `token_usage`
(`contracts/token_usage.py:67-68`), so the **repository** derives those two
lines from `token_usage`. A plugin never puts them in `billing.usage`, so each
measure has one source. The cache-read line is derived only when
`cached_prompt_tokens` is null: the gateway and OpenRouter build `token_usage`
through `TokenUsage.from_dict` (`gateway.py:503`, `openrouter.py:203`), which
can fill both fields from one usage object (`contracts/token_usage.py:236-255`),
and the same tokens must not appear in the column and in a line.

### 4.2 Cost verdict (new columns on `calls`)

| column | meaning |
|---|---|
| `cost_status` | `REPORTED`, `COMPUTED`, `UNKNOWN`, `NOT_BILLABLE`, `NOT_INCURRED` or `CHARGED_ON_PAIRED_ROW`. Not null. |
| `cost_amount`, `cost_currency` | Required for `REPORTED` and `COMPUTED`; null otherwise. |
| `cost_source` | `PROVIDER_RESPONSE` with `REPORTED`; `CLIENT_LIBRARY` or `PRICE_TABLE` with `COMPUTED`; null otherwise. |
| `price_table`, `price_table_version`, `priced_as` | Required with `PRICE_TABLE`; null otherwise (see price-table identity). |
| `cost_unknown_reason` | Required for `UNKNOWN`; null otherwise. A closed enum (below). |
| `transport_call_id` | On a row that carries the charge for another row: the `call_id` of that `CHARGED_ON_PAIRED_ROW` row. Null otherwise. |

The pairings in the table are CHECK constraints, in the style of the existing
`calls_has_parent` check. New CHECKs must pass the PostgreSQL testcontainer
run as well as SQLite: PostgreSQL reflects a one-element `IN` as `=`.

- **Money is an integer.** `cost_amount` is a `BigInteger` counting
  billionths of the currency unit (a 32-bit integer would overflow at about
  2.15 units per call). The float that today's pricing code returns is
  converted once, in the core pricing function, through its decimal text
  (`Decimal(repr(x))`), scaled, then rounded half to even; never by rounding
  `x * 1e9` as a binary float. Nothing in the new record sees a float. The
  retained payload keeps its float `provider_cost` as evidence
  (`contracts/call_data.py:237`), and the composer keeps its float through a
  wrapper with today's signature (`web/composer/llm_response_parsing.py:649`,
  `:835`). (Method and rounding mode: this design's call.)
- **`NOT_BILLABLE`** is for calls that carry no charge of their own: redirect
  hops (`contracts/enums.py:383`, `HTTP_REDIRECT`), polls of a long-running
  operation (INFERRED: each poll is its own call row; confirm when building),
  local filesystem calls, writes to the operator's own database, and the
  gateway's readiness check (`plugins/transforms/llm/providers/gateway.py:878`).
- **Transport rows (`CHARGED_ON_PAIRED_ROW`).** The gateway and OpenRouter
  LLM providers write two rows per call. The shared HTTP client writes a raw
  `HTTP` transport row, and the provider then writes the logical `LLM` row
  (`gateway.py:537-541`). The project rule reads "transport rows never carry
  the charge" (`web/execution/service.py:1058-1060`).
  - The transport row is recorded `CHARGED_ON_PAIRED_ROW`, a stored marker
    that no other kind of row uses. It is not `NOT_BILLABLE`, so the roll-up
    can tell a transport row from a free `HTTP` row.
  - The charge sits on the `LLM` row, which **must** record
    `transport_call_id` whenever its provider writes a transport row. The
    providers' LLM audit parent enforces this; it is not optional.
  - The audited HTTP client hands back the `call_id` of the row it wrote:
    on the returned response wrapper, and on every client error it raises.
    Today that id stays inside the client (`plugins/infrastructure/clients/http.py:1715`,
    `:1757`), and the gateway sees only the response (`gateway.py:726-741`).
  - The provider writes no `LLM` row when anything other than a client error
    escapes after the HTTP row exists: a failure while recording the `LLM`
    row, a fence refusal of either row, cancellation or shutdown
    (`gateway.py:693-695`, `providers/openrouter.py:510`).
  - A `CHARGED_ON_PAIRED_ROW` row, recorded or refused, is **paired** when
    any row or refusal record points at it. A paired one stays out of
    "k of n billable calls", so no call is counted twice. An unpaired one
    counts as a billable `UNKNOWN` / `FAILED_CALL_BILLING_UNKNOWN` call,
    so a sent request never drops out of the count.
- **Sink effects.** The sink-effect lifecycle writes its own call rows
  (section 2). Each sink's effect adapter declares a fixed verdict per
  attempt action and call kind. It is not persisted as a verdict: the
  lifecycle derives it from the attempt's stored `action` and `call_kind`
  (both columns of `sink_effect_attempts`) through that declaration when it
  writes the row. A response-lost row records `UNKNOWN` /
  `FAILED_CALL_BILLING_UNKNOWN`, unless its action and kind are declared
  `NOT_BILLABLE`, which it keeps.
  Every fresh member is reconciled before it is committed, with the same
  call kind (`engine/executors/sink_effects.py:913-930`, `:1029-1037`,
  `:1080-1090`). The reconcile is a real request: a Power Automate `status`
  POST, which triggers a flow run (`plugins/sinks/power_automate.py:351-355`),
  or a Dataverse GET (`plugins/sinks/dataverse.py:787`). It counts as its own
  call. The Power Automate sink declares its reconcile action billable,
  because the status POST triggers a flow run (this design's call); whether
  Dataverse's reconcile GET is billable is open (section 13, point 2).
  The Power Automate client also writes an audited-client row for the same
  request (`plugins/infrastructure/clients/power_automate.py:313`, `:327`).
  It is paired the same way: that row is `CHARGED_ON_PAIRED_ROW`, and the
  effect row carries the verdict and its `transport_call_id`.
  - **Invariant: a request sent by a sink effect counts at most once in
    n**, on the returned path and on the response-lost path alike. (Not yet
    met on re-execution: section 13, point 1.) (Today
    the audited row's `call_id` reaches only the returned path,
    `clients/power_automate.py:337-345`.)
  - **Invariant: a sink-effect attempt that provably sent nothing is never
    billable.** Its response-lost row records `NOT_INCURRED` when the
    adapter's error carries the not-sent fact (a limiter refusal,
    `plugins/infrastructure/clients/dataverse.py:742-750`; a request refused
    as too large before sending, `plugins/sinks/power_automate.py:313-314`).
    Every other loss stays `UNKNOWN`.
  - **Invariant: an INTENT sink-effect attempt counts in the run figures as
    its response-lost row would, only when no call row or refusal record for
    that request exists.** A write that returned just as the leader was lost
    leaves only that attempt until the effect is executed again
    (`engine/executors/sink_effects.py:1117`,
    `core/landscape/execution/sink_effect_lifecycle.py:707-711`). For a sink
    whose client writes its own audited row (Power Automate), that audited
    row or its refusal record is the request's trace, so its INTENT attempt
    never counts; the unpaired audited trace counts once (above). The
    adapter's declaration states whether its client writes an audited row.
    A counted INTENT attempt carries no amount, falls in its node's overhead
    bucket, and is exported as its own record type (section 8), so the
    summary's n and the export count agree.
  - Required tests, counted per member (the reconcile, then the commit):
    1. a Power Automate member whose commit is (a) applied with a 200,
       (b) answered with an HTTP 500 or (c) answered with a 200 of the wrong
       media type counts exactly two billable calls: one reconcile, one
       commit;
    2. a Dataverse member whose commit is refused by its limiter, and a
       Power Automate member whose commit is refused as too large by the
       sink's own size check (`plugins/sinks/power_automate.py:313-314`),
       each count exactly one billable call: the reconcile, and zero for the
       commit (the Dataverse figure depends on section 13, point 2);
    3. when leadership is lost after a sink commit returns, and before the
       effect is executed again, the run summary's n counts that commit
       exactly once, for a Dataverse member (through its INTENT attempt) and
       for a Power Automate member (through its audited row or refusal
       record, not the attempt).
- **Currency.** No response parser reads a currency today (`llm_pricing.py`,
  `gateway.py`, `openrouter.py` and `plugins/llm/pricing.py` were searched).
  The currency is therefore a fixed declaration per pricing route, held in
  code beside the price source and never parsed per call:
  - the bundled catalogue prices in US dollars (INFERRED from the library);
  - a provider-reported figure takes the unit that the route declares.
    Whether the gateway's and OpenRouter's reported figure is dollars or
    credits is settled by the build when it fills the route-to-currency
    table (section 11, question 2).
- **`NOT_INCURRED`** is for replayed calls, where no live call was made. The
  repository sets it whatever the plugin passed when the run mode is
  `REPLAY` **and** the row has a `source_call_id` (`schema.py:2402`). Keying
  on `source_call_id` alone is wrong: the repository admits it in any
  non-live mode, verify included (`core/landscape/execution/calls.py:518-533`).
  A verify-mode call is live and billed. A replayed row keeps the usage lines
  the plugin passed, and usage roll-ups leave `NOT_INCURRED` rows out. The
  same override applies to a refusal record: a refused replayed call is
  `NOT_INCURRED`, not billable.
- **`NOT_INCURRED`** also covers a call recorded but never sent (section 2).
  It is decided at write time, by the code that records `request_sent=False`:
  that fact sits in the call's error data, not in a column, so a roll-up
  cannot decide it later. The limiter refusal carries it as an attribute
  (`plugins/infrastructure/clients/http.py:257`), so a provider writing the
  logical row for the same refused request passes `NotIncurred` too. Every
  client that can refuse before sending must expose the same fact; the build
  checks each one.
- **`cost_unknown_reason`** is one of: `PROVIDER_DID_NOT_REPORT`,
  `NO_PRICE_TABLE_FOR_SERVICE`, `PRICE_TABLE_UNAVAILABLE`,
  `MODEL_NOT_IN_PRICE_TABLE`, `PRICE_NOT_LOOKED_UP`,
  `PRICE_CALCULATION_FAILED`, `USAGE_INCOMPLETE`,
  `FAILED_CALL_BILLING_UNKNOWN`, `RESPONSE_NOT_PARSED` or
  `PLUGIN_DOES_NOT_REPORT`.

**Mapping from today's tags.** The general record gets its own neutral enum
in `contracts/`; the composer type is left alone.
- `response_usage.cost` becomes `REPORTED` with source `PROVIDER_RESPONSE`.
- `_hidden_params.response_cost` becomes `COMPUTED` with source
  `CLIENT_LIBRARY`. The code says the library stores a calculated cost there
  (`core/llm_pricing.py:256-259`).
- `litellm.cost_per_token` becomes `COMPUTED` with source `PRICE_TABLE`.
- `not_available` becomes `UNKNOWN`, with a reason. Today the pricing code
  (`calculate_missing_provider_cost` at `core/llm_pricing.py:631` and the
  functions around it, `:286-312` and `:748-770`) returns the same
  `not_available` tag from about fifteen exits, so the build changes the
  return to carry a reason per exit:

| exit (READ, `core/llm_pricing.py`) | reason |
|---|---|
| no response at all (`:269-270`) | `PROVIDER_DID_NOT_REPORT` |
| malformed optional counters (`:641-642`); no prompt or completion count (second half of `:646`); cached above prompt or reasoning above completion (`:648-651`) | `USAGE_INCOMPLETE` |
| no pricing model configured (first half of `:646`) | `PRICE_NOT_LOOKED_UP` |
| unrecognised service tier, which comes from the response (`:643-644`, `:297`) | `RESPONSE_NOT_PARSED` |
| pricing library not installed (`:653-662`) | `PRICE_TABLE_UNAVAILABLE` |
| the model name would sign in, or would query a provider (`:664-673`) | `PRICE_NOT_LOOKED_UP` |
| the catalogue has no entry for the model: `get_model_info` raises (`:676`; MEASURED on the installed library 1.102.2 with the bundled map: an unmapped name raises, and today's code logs `calculator_exception`; a mapped control model prices) | `MODEL_NOT_IN_PRICE_TABLE` |
| no real rates in the catalogue (`:677-678`); cache-write rate missing (`:690-697`) | `MODEL_NOT_IN_PRICE_TABLE` |
| the cost calculation raised, or returned a malformed result (`:720-755`) | `PRICE_CALCULATION_FAILED` |
| malformed reported value (`:758-770`); malformed private data (`:306-312`) | `RESPONSE_NOT_PARSED` |

  Today one `try` covers both the catalogue lookup and the calculation, so
  the build splits it: a lookup failure and a calculation failure are
  different reasons. `:646` is one condition today; the build splits it with
  the pricing-model check first.

  Precedence: a failed call with no reported cost records
  `FAILED_CALL_BILLING_UNKNOWN`. Otherwise the first exit the pricing
  function reaches decides the reason, so the order of its checks is the
  precedence order and the result is deterministic.

**Price-table identity.** The only price table in the tree is the client
library's model catalogue (`core/llm_pricing.py`), pinned only by a
dependency range (`pyproject.toml:144`). Nothing records which catalogue
priced a call. The catalogue is chosen when the library is imported, not at
run start: the policy only sets a default (`core/litellm_policy.py:6-8`), and
a remote fetch that fails silently falls back to the bundled map. The
installed library (1.102.2) reports what it actually loaded through
`get_model_cost_map_source_info()`: the source, any fallback reason, the load
time and a revision id of the loaded map. For `PRICE_TABLE` rows, read once
at run start from the library, never from the environment:
- `price_table` = the source the library reports it loaded (bundled or
  remote).
- `price_table_version` = the library's revision id of the loaded map, with
  the library version for the bundled map.
- `priced_as` = the configured pricing model name.

If the dependency floor (`>=1.102.0`) lacks that call, the build raises the
floor or records no `PRICE_TABLE` figure for a remote map. Not checked at the
floor.

`CLIENT_LIBRARY` rows leave all three null. The library priced those under
whatever model identity it resolved from the response
(`core/llm_pricing.py:679-681`), so naming the configured model would be
false.

A `COMPUTED` figure is the list price at run time.

## 5. Plugin interface

One typed value is passed wherever a call is already recorded:

```
CallBilling(
    usage: tuple[UsageLine, ...],
    cost: ReportedCost | ComputedCost | UnknownCost | NotBillable | NotIncurred
          | ChargedOnPairedRow,
)
```

These are frozen dataclasses over enums and integers, checked with
`isinstance` against owned classes (ADR-032).

- **Attach point.** A `billing` argument goes on `record_call` and
  `record_operation_call` (`core/landscape/execution/calls.py:581`, `:809`),
  beside `token_usage` (`:597`). The repository writes the call row, its cost
  columns and its usage lines in one transaction. Several funnels lead there:
  the audited-client helper (`plugins/infrastructure/clients/base.py:155-229`),
  the LLM audit parent used by the gateway and OpenRouter
  (`plugins/transforms/llm/provider.py:154-235`), and the plugin context's
  `record_call` and `record_row_call` (`contracts/plugin_context.py:417`,
  `:337-362`). The argument is threaded through the execution repository,
  the plugin audit writer and the audit protocols as well (section 12).
- **The other two writers.** The sink-effect lifecycle takes its verdict from
  the effect adapter (section 4.2). A fence-refused call carries the same
  `billing` on its refusal record that its row would have had (section 6).
- **No default.** `token_usage` defaults to unknown; `billing` is required.
  Every call site then makes a stated decision, and "forgot to report"
  becomes a type error, not a silent gap (adopted: section 11, question 6).
- **Services behind the shared HTTP client need one more step.**
  - The problem: the HTTP client writes the call row itself
    (`plugins/infrastructure/clients/http.py:609-618`), before the transform
    parses the body. So the Azure services, search, `web_scrape`,
    `blob_fetch` and the gateway's transport rows cannot hand over billing
    afterwards.
  - The design: the caller passes a typed `BillingRule` with the request. It
    is either a fixed verdict (a poll is `NOT_BILLABLE`; a fetch records
    `BYTES_IN` measured from the response; the gateway's and OpenRouter's
    request is `CHARGED_ON_PAIRED_ROW`) or an owned parser that the client
    runs on the response before its single write.
  - `BillingRule` is a **required** argument, with no default, on every
    public request method of the audited HTTP client. Most spending services
    record through this client, so a default there would undo the guarantee
    above.
  - If the parser fails, the call records `UNKNOWN` /
    `RESPONSE_NOT_PARSED`, and the row does not fail.
  - Rejected: a second write keyed by `call_id`. It breaks the not-null
    status and leaves a window in which a call has no verdict.
  - Main build risk: this part is INFERRED and needs the most care.
- **Plugins report usage; core prices.**
  - A plugin parses the Tier 3 response at its boundary into usage lines.
    Guardrails already does this into a typed value
    (`guardrails_client.py:144`, `:198`).
  - Money is computed by one core function that extends the existing
    extraction (`core/llm_pricing.py:286`) and returns a reason with every
    unknown (section 4.2).
  - No price table exists for any non-LLM service. Those calls record usage
    with `UNKNOWN` / `NO_PRICE_TABLE_FOR_SERVICE`. No price is invented.
- **A declaration for coverage.** Each plugin instance states what it can
  report:
  - `NO_EXTERNAL_SPEND`
  - `USAGE_ONLY`
  - `USAGE_AND_COST`
  - `SPENDS_BUT_DOES_NOT_REPORT`

  The declaration is per instance, because an LLM node's answer depends on
  its provider. It is written to the run's `nodes` row, so coverage is
  answered from the Landscape, not from the live registry. It replaces the
  estimate's `known_row_cost()` hook (`plugins/infrastructure/base.py:1987`),
  which goes with the estimate. The `database` sink declares
  `NO_EXTERNAL_SPEND`.

## 6. Roll-up

Nothing above the call is stored. Every figure is a query over `calls`, the
refusal records and the counted INTENT sink-effect attempts (section 4.2).

- **Row, by node.** Calls join node states, which join tokens, which give
  `row_id` (`schema.py:1589`, `:879`). The result is grouped by
  `(row_id, node_id)`. Each cell holds three things: the known amount, "k of
  n billable calls priced", and the unknown reasons.
- **Repeated attempts count.** The money was spent, so every attempt is in
  the total.
  Failed LLM calls already carry a cost (`contracts/call_data.py:284-286`).
  One sub-figure is shown: "of which repeated attempts". For each token at
  each node, the first state is the one with the earliest `started_at`
  (`schema.py:1602`), ties broken by `attempt`; every later state of that
  pair is a repeated attempt. Buffering a token into a batch writes no node
  state (the only node-state opener in `engine/executors/aggregation.py` is
  the flush, `:852`), so a batch's first flush is not a repeat. That covers retries within a run, a work item reclaimed after a
  peer's lease expired (`engine/scheduler_drain.py:962-973`), a node run
  again after a resume, and the flush of a retry batch (it is a second state
  of the same first-member token at the same node,
  `engine/executors/aggregation.py:852-860`). A node that a restored token
  reaches for the first time after a resume is not a repeat. The figure is
  decided from stored node states alone; it does not depend on how `attempt`
  is numbered (resume offset `engine/executors/transform.py:911-913`, lease
  rotation, retry index), and no batch is counted twice. Splitting it by
  cause (retry, lease reclaim, resume) is left for later; the scheduler's
  reclaim events and `resume_checkpoint_id` (`schema.py:1618`) would allow
  it.
- **Fork, expand and coalesce.** Children share the source row's `row_id`, so
  all branches sum to that row. A per-token view underneath shows the branch
  for anyone who wants it.
- **Batches are marked shared, not allocated.**
  - Each member row shows the batch cost as "shared with N rows: X", outside
    that row's own total. An even split would be a made-up number. A surface
    may show "X / N" only as a labelled derived figure.
  - **The batch's row set.** `batch_members` holds tokens, not rows
    (`schema.py:2591-2603`), and members can share a `row_id` (an expand
    before the aggregation, for example). The row set is the distinct
    `row_id`s behind the members. Where a member itself descends from an
    earlier transform-mode batch, that member contributes the earlier
    batch's row set instead, recursively. N is the size of the row set.
  - **What is shared.** Two kinds of call serve the whole batch, and both
    are shared:
    1. calls on the batch's flush node state;
    2. calls on every token descended from a transform-mode batch output,
       at any later node. These tokens carry the `row_id` of one member
       (section 2), so a naive join charges all later spend to that one
       row. The lineage hop: the batch's expansion group
       (`batches.expansion_group_id`, `schema.py:2572`) reaches its child
       tokens through `token_lineage_frames` (kind `EXPAND`, `group_id`;
       `schema.py:1389-1406`), the join the restore code uses
       (`core/landscape/scheduler/restore_read_model.py:1239-1270`).
       Descendants follow by recursion over `token_parents`
       (`schema.py:1571-1581`), which forks, expands and coalesces all
       write.
    Treating the second kind as shared is this design's reading of the
    adopted batch ruling (section 11, question 3).
  - **Chained batches.** A call that descends from more than one
    transform-mode batch belongs to the **nearest** one. Its row set already
    reaches back through the earlier batch (above). Each shared call is
    summed once in the run's shared figure.
  - **Detecting the flush state.** The flush state belongs to the first
    member's token, and `batches.aggregation_state_id` is written only when
    the batch completes. After a crash mid-flush, resume closes the batch
    failed with that link still null (`engine/orchestrator/resume.py:1499-1508`).
    The build writes the link when the flush state opens. Node kind alone
    finds a flush state but not its batch, because a retry batch copies its
    members and the first member then belongs to two batches at one node.
    `aggregation_results.aggregation_state_id` (`schema.py:2610`) is a second
    link, for completed batches only.
  - Reachability: no spending transform is batch-aware today, so kind 1 does
    not occur yet. Kind 2 does: an LLM node placed after an aggregation.
  - A required test: a node after a transform-mode aggregation spends money,
    and every member row shows it as shared while no member row owns it. A
    second case chains two transform-mode aggregations with spend after
    each. The run-total identity below cannot catch these mistakes, because
    a misattributed amount still balances.
- **Operation calls.** Operation calls of any node have no row. They form a
  per-node run-overhead bucket, grouped by `operation_type`: source loads,
  sink writes, and runtime preflights (including the gateway's bounded real
  completion and the preflights resume and leader drain run again,
  `engine/orchestrator/resume.py:1300`, `engine/orchestrator/leader_drain.py:168`).
  An LLM source lands here.
- **Calls refused after dispatch.** A fence-refused call has no `calls` row.
  Its refusal record carries its `billing` (section 5), its cache counts and,
  when it carries the charge for a paired row, its `transport_call_id`. The
  run summary shows these calls in their own bucket: "N calls refused after
  dispatch", with their known amount and coverage.
  - Count only `fence_refusal` events whose context holds `refused_call`.
    The leader and membership fences write a second event of their own
    (section 2), which would otherwise count each call twice.
  - The same verdict rules apply as to a recorded row. A refused
    `NOT_BILLABLE` call (a real poll, say) is not billable. A refused
    `CHARGED_ON_PAIRED_ROW` row with nothing pointing at it is a billable
    `UNKNOWN` call (section 4.2), so a sent request is never left out.
  - The refusal write is best effort (section 2). A sent call can still be
    missing in two ways, both stated in section 7: a refusal lost to a
    database fault, and a call in flight when its process died before any
    record was written. Whether the refusal write can be made more durable
    is left to the builder (section 12).
- **Run total.** Summed from calls, refusal records and counted INTENT
  sink-effect attempts (section 4.2), never from rows. The
  identity to test is: row-owned + shared + overhead + refused after dispatch
  = run total, per currency.
- **Coverage.** The denominator is the nodes that declared external spend.
  - Node level, for example: "money known for 3 of 12 spending nodes; usage
    only for 6; nothing reported for 3".
  - Call level, for example: "412 of 430 billable calls priced". Billable
    calls are every recorded or refused call whose verdict is `REPORTED`,
    `COMPUTED` or `UNKNOWN`, plus each unpaired `CHARGED_ON_PAIRED_ROW`
    row, plus each counted INTENT sink-effect attempt. `NOT_BILLABLE`,
    `NOT_INCURRED` and paired rows are never billable. The export holds a
    record for every call counted in n.

## 7. Honesty: what the record can and cannot know

**It can know:**
- what the provider or gateway put in the response for that call;
- tokens and the unit counts the service returned;
- a list-price computation against a named, versioned table;
- that a call happened and was not priced, with the reason.

**It cannot know:**
- negotiated rates, commitments, provisioned capacity, free tiers, tax or
  currency conversion;
- the vendor's rounding (per 1,000 characters, per page);
- spend a service does on our behalf, such as an index vectorizer embedding a
  query or a generative analyzer's own model tokens;
- retries hidden inside an SDK, unless the client reports its attempt count
  (record that as a `REQUESTS` line measured from the response);
- whether a timed-out or failed call was billed;
- a call refused by a fence whose refusal record was itself lost to a
  database fault (section 6);
- a call in flight when its process died or lost authority before any
  record of it was written, until a resume reconciles it;
- storage, egress, tracing ingestion, or host compute;
- price changes after the run.

So the label on every surface is "recorded external-service spend (a floor)",
never "run cost". This matches the maintainer's own figure (paraphrase): the
system sees only part of the real cost, and the display must say so.

## 8. Schema (the next schema step)

- New table `call_usage`: a foreign key to `calls`, unique on
  `(call_id, line_index)`, and `quantity >= 0`.
- `calls`: the cost columns and `transport_call_id` in section 4.2, plus the
  consistency CHECKs. `cost_amount` is a `BigInteger`, like the token columns
  (`schema.py:2423-2426`).
- `nodes`: one `cost_reporting` column (the declaration).
- The fence-refusal record and its event context gain the `billing` fields
  (usage lines are a nested list, so the flat scalar context becomes a typed
  nested shape), the cache-write and cache-read counts, and
  `transport_call_id`.
- `batches.aggregation_state_id` is written when the flush state opens, not
  only at completion (section 6).
- Exporter: new cost fields on call records, a `call_usage` record type, a
  refused-call record type, and a record type for a counted INTENT
  sink-effect attempt, so exports hold every call counted in n.

**Old stores.** This change rides the next schema step and follows the
store's existing epoch rule. The rule is stated at
`core/landscape/schema.py:240-248` (the current epoch is 51, `:487`) and
enforced at `core/landscape/database.py:1420-1441` and `:1497`. Under that
rule, a populated store from an earlier epoch is refused, with the message
"preserve this store unchanged and configure an explicitly new Landscape
database" (`database.py:1423-1427`). The old store is kept as it is and is
never written again. So no row from before the schema step ever needs a cost
status, `cost_status` can be NOT NULL, and no migration or backfill path
exists. If the schema step adopts a different rule for keeping old runs,
`cost_status` gains a `NOT_RECORDED` member for those rows, and the CHECKs
admit it.

Upgrade-note lines:

- "The audit database schema changes. An audit database from an earlier
  release is refused: keep it unchanged and configure a new audit database
  for this release. Finish or export earlier runs first."
- "Each external call now records its reported usage and a cost status. A
  missing cost carries a reason and is never shown as zero."
- "Exports gain cost fields on call records and a usage record type."
- "The pre-run cost estimate is removed. The validation API no longer
  returns the `known_costs` field."

## 9. The pre-run estimate: what goes, what stays

The estimate is removed by ruling (section 1). It is a separate build item.
That removal must **keep** the post-call pricing code that this design reuses,
and the tests that guard it.

**Keep (READ, `src/elspeth/core/llm_pricing.py`):**
- `provider_cost_from_response` (`:251`), `provider_cost_from_captured_usage`
  (`:286`), `calculate_missing_provider_cost` (`:631`) and
  `validated_provider_cost` (`:758`). These produce today's per-call cost and
  its source tag.
- Their shared private helpers: `_checked_provider` (`:97`),
  `_cache_write_prices_available` (`:553`), `_catalog_token_prices_available`
  (`:611`) and `_validated_calculated_cost` (`:748`), and the helpers the
  composer imports across modules (`_merge_pydantic_extra`,
  `_provider_field`, `_provider_field_map`, `_token_usage_from_usage`;
  `web/composer/llm_response_parsing.py:57-68`).
- `resolution_signs_in` (`:44`), `model_info_queries_provider` (`:71`) and
  `_resolved_provider` (`:81`), with `PROVIDERS_QUERIED_FOR_MODEL_INFO`
  (`:58`). The estimate added them, but the post-call
  `calculate_missing_provider_cost` now calls them (`:664-673`): they stop a
  price lookup from authenticating or calling a provider's server. The
  composer's strict transport uses `resolution_signs_in` too
  (`web/composer/strict_transport.py:135-137`).
- The gateway and OpenRouter pass the response observed by
  `CompletionParser` to `provider_cost_from_response` on failed calls.
  This preserves billable usage from readable error bodies without
  parsing a completion twice.
- The `pricing_model` setting (`plugins/transforms/llm/base.py:269`). The
  gateway, OpenRouter, Azure and Bedrock providers use it for post-call
  pricing.
- Everything in `core/llm_pricing.py` not listed under "goes" below stays,
  including kept-path helpers not named here (for example
  `_pydantic_extra_fields` `:335`, `_provider_details_payload` `:422` and
  `_pricing_usage_optional_fields_valid` `:498`).
- **The guard tests are rewritten, not deleted.** The tests that prove the
  kept pricing path never signs in, never queries a provider and never opens
  a connection live in the estimate's test file
  (`tests/unit/plugins/transforms/llm/test_known_row_cost.py`), mixed with
  estimate-only tests. The docstring of `PROVIDERS_QUERIED_FOR_MODEL_INFO`
  (`core/llm_pricing.py:58-68`) names the offline gate there as its upgrade
  gate. The tests that guard kept code are:
  - `:1045`, a sign-in pricing model is never resolved by runtime cost
    recovery;
  - the kept-path halves of `:1057` (a provider queried for model info is
    never priced) and `:1153` (a resolved provider that is not a string
    raises);
  - the class gate at `:1292-1323`, which drives every catalogue key and
    every provider and checks that no cost path opens a connection, with its
    `sign_in_spy` fixture (`:981-984`), its "at least 100 providers" control
    and its connection-refused child process.

  The gate's child script imports estimate symbols today (`:1249-1255`), so
  these are rewritten to drive only `calculate_missing_provider_cost` and
  `provider_cost_from_response`, in a test file for the kept code. The
  docstring is updated to point there. `:1021`, `:1136`, `:1144`, `:1164`
  and the cold-import test at `:1205` exercise the estimate only and go with
  it.

**Order and ownership.** The estimate's removal lands before this build.
This build adds the per-node declaration in place of the removed hook; the
graph badge follows in the release after it (section 11, question 9). The two
cost systems never ship side by side, because the intent is a single cost
system.

**Goes with the estimate (READ; nothing here is used by kept code, by an
import search over `src/elspeth`):**
- in `core/llm_pricing.py`: `resolve_known_cost_identity`,
  `known_uncached_input_cost`, `resolve_tokenizer_model` and
  `KnownInputPricingError`, with the estimate-only helpers
  `_litellm_model_name` (`:104`), `_catalogue_admits` (`:165`) and
  `_catalog_entry_readable` (`:189`), and the module-level import at `:24`;
- the estimate types in `contracts/plugin_cost.py` and
  `contracts/known_cost_pricing.py`;
- the tokenizer module `core/known_cost_tokenizer.py`, and the direct
  `tiktoken` dependency that exists only for it (`pyproject.toml:145`,
  `:189`, `:242`);
- the per-node `known_row_cost()` hook, which section 5's declaration
  replaces;
- the LLM transform's estimate code in `plugins/transforms/llm/transform.py`
  (imports `:40-63`, `:90`; `_MODEL_IDENTITY_ROUTES` `:1272`;
  `_call_input_cost` `:1275`; `_known_cost_identity`, `_known_cost_encoding`
  and `known_row_cost` `:1518-1642`), and
  `plugins/transforms/llm/known_cost.py`;
- the validation hook and the cost collector in
  `web/execution/known_costs.py`;
- the public validation API's estimate: `KnownCostsUnavailableReason`,
  `KnownCostNodeState`, `KnownCostNode`, `KnownCostsReport` and the
  `known_costs` response field (`web/execution/schemas.py:19`, `:293-351`),
  the routes that return it (`web/execution/routes.py:92-93`, `:967-1001`),
  `validate_state_with_known_costs` (`web/execution/protocol.py:144-152`,
  `web/execution/service.py:3919`, with the `known_costs_sink` path at
  `:1856-1939`) and
  `validate_pipeline_with_known_costs` (`web/execution/validation.py:108`,
  `:127-128`, `:506-528`). Removing the field is an API change, stated in the
  upgrade notes (section 8);
- in the frontend: the graph view's cost block, its copy in
  `web/frontend/src/lib/knownCostCopy.ts`, the `known_costs` response type
  (`web/frontend/src/types/index.ts:659-675`), its handling in
  `stores/executionStore.ts`, and their tests.

The new unknown reasons `MODEL_NOT_IN_PRICE_TABLE` and `PRICE_NOT_LOOKED_UP`
mirror names the estimate already uses. They are redefined in the new neutral
enum, not imported from the estimate types.

## 10. Surfacing

- **Run result (CLI and API):** one line giving the known spend, the call
  coverage and the node coverage, and the count refused after dispatch when
  there is one.
- **Row view:** a per-node table for the row showing the amount, the
  coverage, and the reason when unknown, then "shared" and "repeated
  attempts" lines.
- **Graph view:** a per-node badge where the estimate's cost block sits today
  (`web/frontend/src/components/inspector/GraphView.tsx`). It has three
  visibly different states: priced, usage only, and not reported.
- **Exports:** per-call records are the truth, refused calls and counted
  INTENT sink-effect attempts included (each as its own record type,
  section 8). A per-row-per-node summary record is
  added.
- Everywhere: a cell with no known amount shows its reason, never 0.

Sketch of a row view ("priced" is k of n billable calls with a known amount):

```
Row 1042: recorded external-service spend (a floor)
  node                  spend        priced            note
  classify (llm)        $0.00412     3 of 3 calls      reported by provider
  shield (guardrail)    no price     0 of 2 calls      usage: 14 policy units
  fetch (blob_fetch)    -            -                 not reported
  shared batch (x40)    $0.0310/40   1 call            shared, not allocated
  repeated attempts     $0.00090     1 call            included above
```

## 11. Questions for the maintainer (answered)

**Answered 2026-12-01: the recommendations below are adopted.** The
maintainer's ruling, 2026-12-01: "go with [the design's] recommendations on
all the cost questions" (the bracket replaces an internal name). Question 7
had already been answered on 2026-11-30: "stored cost as well, we should bea
ble to get that from the gateway or report what we did get and what we
didn't".

The route-to-currency table (question 2) is owned by the build. It declares
the currency of every pricing route in code, establishes whether the
gateway's and OpenRouter's reported figure is dollars or credits, and keeps
that declaration current when a route is added or changed.

Each question is kept below with its recommendation, now the decision.

1. **Money representation.** Today's figures are floats
   (`contracts/call_data.py:237`). Recommend an integer count of a small
   fixed unit (billionths of the currency unit), matching the integer token
   columns. Floats do not sum exactly.
2. **Currency.** No response states its currency, so each pricing route
   declares one in code (section 4.2). Is the figure that the gateway and
   OpenRouter report in US dollars or in credits? Recommend: never convert;
   sum per currency; if a route reports credits, give credits a currency
   code of their own. A wrong declaration would mix units in one sum, so the
   route-to-currency table needs an owner.
3. **Batch cost.** Mark it shared, or allocate it by a rule? Recommend
   shared (section 6).
4. **An operator price table for non-LLM services.** Recommend not now:
   record usage, and decide once real usage data exists. The record already
   has room (the `price_table` enum).
5. **Fold the token columns into usage lines?** Recommend no for the first
   build; revisit at the schema break after it.
6. **A required `billing` argument with no default.** Recommend yes,
   accepting a one-time edit of every call site.
7. **Failed calls with no reported cost.** Recommend `UNKNOWN`, counted as
   unpriced, never assumed free.
8. **Per-line amounts.** Recommend none until a provider reports money per
   meter.
9. **What ships in the release after the design.** The schema must land in
   that release's schema step, but the surfaces could follow. Recommend that
   release ships the record, the `billing` interface on every call site,
   exports, and the one-line run-result summary. The row view and the graph
   badge follow in the release after it. The recording is the part that
   cannot be added later without another schema break.

Question 1 fixes the column types, and question 6 sets the size of the
build.

## 12. Left to the builder

- The exact enum members for `unit` and `meter`, settled per plugin from its
  response shapes.
- Whether each long-running-operation poll is its own call row (this decides
  where `NOT_BILLABLE` applies).
- The replay rule's reach beyond the guardrails client and the LLM provider.
- The full inventory of call sites and of the layers the `billing` argument
  is threaded through. Known so far: `core/landscape/execution_repository.py:614`,
  `:700`; `core/landscape/plugin_audit_writer.py:63`, `:104`; the protocols
  in `contracts/audit_protocols.py:51`, `:73`, `:112`, `:134`; and
  `contracts/contexts.py`. Also `pdf_rasterize.py:953`, which records through
  `record_row_call`.
- Whether the fence-refusal write can be made more durable than best
  effort. The fault that loses it is usually the same fault that refused the
  call, so this needs analysis, not a promise.
- That reconciliation records a response-lost row for a sink effect whose
  returned write was refused on leader loss
  (`core/landscape/execution/sink_effect_lifecycle.py:707`).
- Query shapes and indexes for the roll-ups. The batch rules in section 6
  are required.

**Builder notes from the final review, verbatim.** These are below the bar
of a wrong figure or a ruling conflict, and are left to the builder:

- The Power Automate double row is READ, not SUSPECTED: `_PowerAutomateHTTPPost.post_json` writes an audited HTTP row (`plugins/infrastructure/clients/power_automate.py:313`, `:327`), and the lifecycle writes its own (`core/landscape/execution/sink_effect_lifecycle.py:753`, `:999`). Doc :266 can drop "SUSPECTED" and the section 12 bullet at doc :813.
- Returned-path pairing for Power Automate needs the lifecycle to take the audited `call_id` from the adapter's evidence (`plugins/sinks/power_automate.py:341`), because `record_attempt_result` gets only the encoded result (`engine/executors/sink_effects.py:1105-1117`).
- A pre-attempt shutdown writes a zero-call FAILED node state before the first attempt (`engine/processor.py:2401-2433`, called at `:2564`), so under "earliest `started_at`" (doc :453-458) the token's first real spend at that node after a resume is labelled a repeated attempt.
- INFERRED (only the validator was read, not how regions are built): "nearest batch" (doc :499-502) looks unique, because ruling 25 bans aggregations inside every bound region (`core/dag/bound_regions.py:581-621`), so a coalesce, row-union or collector should never join descendants of two batches; confirm when building and state it in one sentence.
- `transport_call_id` is defined as pointing at a `CHARGED_ON_PAIRED_ROW` row (doc :215), but after a limiter refusal the HTTP row is `NOT_INCURRED` (doc :289-294, `plugins/infrastructure/clients/http.py:250-257`), while the `LLM` row "must" still record `transport_call_id` (doc :244-246); the CHECK and the definition must admit a `NOT_INCURRED` target.
- The run-total identity (doc :541-543) should say "per currency" to match the adopted ruling (doc :771-776).
- On the sink-effect path the Dataverse client is built without `on_throttle` (`plugins/sinks/dataverse.py:476-483`), so each 429 re-send in `_send_with_throttle_retry` (`plugins/infrastructure/clients/dataverse.py:643-690`) has no call row of its own; section 7's "retries hidden inside an SDK" should name it.
- A refused call rejected at index allocation has no `call_id` (`core/landscape/run_coordination_repository.py:309-312`), so nothing can point at it; a refused transport row of that kind is always unpaired, which counts it once, correctly. The builder should not try to pair it.

The "doc :NNN" line numbers in these notes refer to the doc at commit
`7c5ad31906`. The first note's two suggested edits were made in the
following commit.

## 13. Open points to settle before building

Both points are UNRESOLVED. This note does not settle them, and building
waits until they are settled.

1. **A Power Automate request can be counted twice after re-execution.**
   Every re-execution of a sink effect first closes its abandoned attempts:
   `_close_abandoned_attempts` turns each INTENT commit or reconcile attempt
   into a response-lost attempt (`engine/executors/sink_effects.py:747-752`,
   `:1780-1790`), which writes a lifecycle call row
   (`core/landscape/execution/sink_effect_lifecycle.py:999-1003`). An INTENT
   attempt holds no evidence (`sink_effect_lifecycle.py:667-668`), so that
   row cannot carry the audited row's `call_id`, and the audited row or its
   refusal record stays unpaired. The request then counts twice. This
   contradicts invariant 1 (section 4.2) until it is settled. Required test 3
   stops before re-execution and does not catch it; once this is settled,
   that test extends to after re-execution.
2. **Whether Dataverse's reconcile GET is billable.** The GET reads one
   record's state (`plugins/sinks/dataverse.py:787`), the same shape as a
   long-running-operation poll, which this note makes `NOT_BILLABLE`. The
   note gives no charge basis for the GET. Required test 2's Dataverse figure
   (one billable call) depends on the answer: if the GET is `NOT_BILLABLE`,
   that figure is zero.
