# Run cost recording: "how much was that run"

Status: design only, for the next schema step. No code, schema or tests change
with this note. Building it waits until that schema step opens.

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
  (`core/landscape/execution/calls.py:738-745`). The refusal record carries
  token usage but no cost (`core/landscape/run_coordination_repository.py:300-332`).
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
measure has one source.

### 4.2 Cost verdict (new columns on `calls`)

| column | meaning |
|---|---|
| `cost_status` | `REPORTED`, `COMPUTED`, `UNKNOWN`, `NOT_BILLABLE` or `NOT_INCURRED`. Not null. |
| `cost_amount`, `cost_currency` | Required for `REPORTED` and `COMPUTED`; null otherwise. |
| `cost_source` | `PROVIDER_RESPONSE` with `REPORTED`; `CLIENT_LIBRARY` or `PRICE_TABLE` with `COMPUTED`; null otherwise. |
| `price_table`, `price_table_version`, `priced_as` | Required with `PRICE_TABLE`; null otherwise (see price-table identity). |
| `cost_unknown_reason` | Required for `UNKNOWN`; null otherwise. A closed enum (below). |
| `transport_call_id` | On a logical `LLM` row only: the `call_id` of its transport row. Null otherwise. |

The pairings in the table are CHECK constraints, in the style of the existing
`calls_has_parent` check. New CHECKs must pass the PostgreSQL testcontainer
run as well as SQLite: PostgreSQL reflects a one-element `IN` as `=`.

- **Money is an integer.** `cost_amount` counts billionths of the currency
  unit. The float that today's pricing code returns is converted once, in the
  core pricing function, rounding half to even. Nothing downstream sees a
  float. (Rounding mode: this design's call.)
- **`NOT_BILLABLE`** is for calls that carry no charge of their own: redirect
  hops (`contracts/enums.py:383`, `HTTP_REDIRECT`), polls of a long-running
  operation (INFERRED: each poll is its own call row; confirm when building),
  local filesystem calls, writes to the operator's own database, and
  **paired transport rows**.
- **Transport rows.** The gateway and OpenRouter LLM providers write two rows
  per call. The shared HTTP client writes a raw `HTTP` transport row, and the
  provider then writes the logical `LLM` row
  (`plugins/transforms/llm/providers/gateway.py:537-541`). The project rule
  reads "transport rows never carry the charge"
  (`web/execution/service.py:1058-1060`).
  - The charge sits only on the `LLM` row. The transport row is recorded
    `NOT_BILLABLE`, and the `LLM` row records `transport_call_id`.
  - An unpaired transport row is a billed call with no verdict. The provider
    writes no `LLM` row when anything other than a client error escapes
    after the HTTP row exists: a failure while recording the `LLM` row, a
    fence refusal, cancellation or shutdown
    (`gateway.py:693-695`, `providers/openrouter.py:510`).
  - When the `LLM` row is refused by a fence, its refusal record carries the
    same `transport_call_id` (section 6), so the pair still exists.
  - A transport row is **paired** when an `LLM` row or a refusal record
    points at it. The roll-up counts an unpaired transport row as a billable
    `UNKNOWN` / `FAILED_CALL_BILLING_UNKNOWN` call. A paired one stays out of
    "k of n billable calls", so no call is counted twice.
- **Sink effects.** The sink-effect lifecycle writes its own call rows
  (section 2). Each sink's effect adapter declares a fixed verdict per effect
  kind, carried on the attempt request, and the lifecycle writes it. A
  response-lost row records `UNKNOWN` / `FAILED_CALL_BILLING_UNKNOWN`.
  SUSPECTED, to confirm when building: the Power Automate client may write an
  audited-client row for the same request
  (`plugins/infrastructure/clients/power_automate.py:128`, `:313`). If so, one
  of the two rows carries the verdict and the other is a paired
  `NOT_BILLABLE` row, as for transport rows.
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
  the plugin passed, and usage roll-ups leave `NOT_INCURRED` rows out.
- **`cost_unknown_reason`** is one of: `PROVIDER_DID_NOT_REPORT`,
  `NO_PRICE_TABLE_FOR_SERVICE`, `PRICE_TABLE_UNAVAILABLE`,
  `MODEL_NOT_IN_PRICE_TABLE`, `PRICE_NOT_LOOKED_UP`, `USAGE_INCOMPLETE`,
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
| malformed optional counters (`:641-642`); no prompt or completion count (`:646-647`); cached above prompt or reasoning above completion (`:648-651`) | `USAGE_INCOMPLETE` |
| no pricing model configured (`:646`) | `PRICE_NOT_LOOKED_UP` |
| unrecognised service tier (`:643-644`) | `MODEL_NOT_IN_PRICE_TABLE` |
| pricing library not installed (`:653-662`) | `PRICE_TABLE_UNAVAILABLE` |
| the model name would sign in, or would query a provider (`:664-673`) | `PRICE_NOT_LOOKED_UP` |
| no real rates in the catalogue (`:677-679`); cache-write rate missing (`:690-697`) | `MODEL_NOT_IN_PRICE_TABLE` |
| calculator raised, or returned a malformed result (`:720-755`); malformed reported value (`:758-770`); malformed private data (`:306-312`) | `RESPONSE_NOT_PARSED` |

  Precedence: a failed call with no reported cost records
  `FAILED_CALL_BILLING_UNKNOWN`. Otherwise the first exit the pricing
  function reaches decides the reason, so the order of its checks is the
  precedence order and the result is deterministic.

**Price-table identity.** The only price table in the tree is the client
library's model catalogue (`core/llm_pricing.py`), pinned only by a
dependency range (`pyproject.toml:144`). Nothing records which catalogue
priced a call. For `PRICE_TABLE` rows:
- `price_table` = the bundled catalogue, or the remote catalogue when the
  operator allowed remote fetch. The policy defaults to bundled
  (`core/litellm_policy.py:6-8`); which one is in force is read once at run
  start.
- `price_table_version` = the installed library version for the bundled
  catalogue; for the remote catalogue, the run start time, because no version
  is available.
- `priced_as` = the configured pricing model name.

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
    cost: ReportedCost | ComputedCost | UnknownCost | NotBillable | NotIncurred,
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
    `BYTES_IN` measured from the response) or an owned parser that the client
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

Nothing above the call is stored. Every figure is a query over `calls`, plus
the refusal records below.

- **Row, by node.** Calls join node states, which join tokens, which give
  `row_id` (`schema.py:1589`, `:879`). The result is grouped by
  `(row_id, node_id)`. Each cell holds three things: the known amount, "k of
  n billable calls priced", and the unknown reasons.
- **Retries count.** The money was spent, so every attempt is in the total.
  Failed LLM calls already carry a cost (`contracts/call_data.py:284-286`).
  Two sub-figures are shown, defined so they do not overlap. Both come from
  stored columns: `attempt` is the resume offset plus the retry index within
  one generation (`engine/executors/transform.py:911-913`,
  `engine/processor.py:2420`), and a re-driven state carries
  `resume_checkpoint_id` (`schema.py:1618`; null in the first run). Group the
  states of one token at one node by `resume_checkpoint_id`:
  - "of which re-driven after a resume": the lowest-attempt state of each
    group whose `resume_checkpoint_id` is set;
  - "of which retries": every other state above its group's lowest attempt,
    plus batches that retry an earlier batch (`retry_of_batch_id`,
    `schema.py:2573`).
- **Fork, expand and coalesce.** Children share the source row's `row_id`, so
  all branches sum to that row. A per-token view underneath shows the branch
  for anyone who wants it.
- **Batches are marked shared, not allocated.**
  - Each member row shows the batch cost as "shared with N rows: X", outside
    that row's own total. N comes from `batch_members`
    (`schema.py:2591-2603`). An even split would be a made-up number. A
    surface may show "X / N" only as a labelled derived figure.
  - **What is shared.** Two kinds of call serve the whole batch, and both
    are shared:
    1. calls on the batch's flush node state;
    2. calls on every token descended from a transform-mode batch output,
       at any later node. These tokens carry the `row_id` of one member
       (section 2), so a naive join charges all later spend to that one
       row. The lineage key is the batch's expansion group
       (`batches.expansion_group_id`, `schema.py:2572`;
       `aggregation_results`, `schema.py:2608-2615`) followed through
       `token_parents` (`schema.py:1571-1581`).
    Treating the second kind as shared is this design's reading of the
    adopted batch ruling (section 11, question 3).
  - **Detecting the flush state.** The flush state belongs to the first
    member's token, and `batches.aggregation_state_id` is written only when
    the batch completes. After a crash mid-flush, resume closes the batch
    failed with that link still null (`engine/orchestrator/resume.py:1499-1508`).
    The build either writes the link when the flush state opens, or detects
    flush states by node kind. Joining through the link as it is written
    today would miss them.
  - Reachability: no spending transform is batch-aware today, so kind 1 does
    not occur yet. Kind 2 does: an LLM node placed after an aggregation.
  - A required test: a node after a transform-mode aggregation spends money,
    and every member row shows it as shared while no member row owns it.
    The run-total identity below cannot catch this mistake, because a
    misattributed amount still balances.
- **Operation calls.** Operation calls of any node have no row. They form a
  per-node run-overhead bucket, grouped by `operation_type`: source loads,
  sink writes, and runtime preflights (including the gateway's bounded real
  completion and the preflights resume and leader drain run again,
  `engine/orchestrator/resume.py:1300`, `engine/orchestrator/leader_drain.py:168`).
  An LLM source lands here.
- **Calls refused after dispatch.** A fence-refused call has no `calls` row.
  Its refusal record carries its `billing` (section 5) and, for a logical
  `LLM` call, its `transport_call_id`. The run summary shows these calls in
  their own bucket: "N calls refused after dispatch", with their known amount
  and coverage. They are never silently absent. A refused call whose verdict
  is `NOT_BILLABLE` (a refused transport row, for example) is not a billable
  call, exactly as for a recorded one.
- **Run total.** Summed from calls and refusal records, never from rows. The
  identity to test is: row-owned + shared + overhead + refused after dispatch
  = run total.
- **Coverage.** The denominator is the nodes that declared external spend.
  - Node level, for example: "money known for 3 of 12 spending nodes; usage
    only for 6; nothing reported for 3".
  - Call level, for example: "412 of 430 billable calls priced". Billable
    calls include unpaired transport rows and refused calls, but never a
    `NOT_BILLABLE` verdict.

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
- storage, egress, tracing ingestion, or host compute;
- price changes after the run.

So the label on every surface is "recorded external-service spend (a floor)",
never "run cost". This matches the maintainer's own figure (paraphrase): the
system sees only part of the real cost, and the display must say so.

## 8. Schema (the next schema step)

- New table `call_usage`: a foreign key to `calls`, unique on
  `(call_id, line_index)`, and `quantity >= 0`.
- `calls`: the cost columns and `transport_call_id` in section 4.2, plus the
  consistency CHECKs.
- `nodes`: one `cost_reporting` column (the declaration).
- The fence-refusal record gains the `billing` fields and
  `transport_call_id`.
- Exporter: new cost fields on call records and a `call_usage` record type.

**Old stores.** This change rides the next schema step and follows the
store's existing epoch rule. The rule is stated at
`core/landscape/schema.py:240-248` (the current epoch is 51, `:487`) and
enforced at `core/landscape/database.py:1420-1441` and `:1497`. Under that
rule, a populated store from an earlier epoch is refused and must be deleted
and recreated. So no row from before the schema step ever needs a cost
status, `cost_status` can be NOT NULL, and no migration or backfill path
exists. If the schema step adopts a different rule for keeping old runs,
`cost_status` gains a `NOT_RECORDED` member for those rows, and the CHECKs
admit it.

Upgrade-note lines:

- "The audit database schema changes. An audit database from an earlier
  release must be deleted and recreated; finish or export earlier runs
  first."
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
- `observe_http_provider_cost` in `plugins/llm/pricing.py:19`: the post-call
  cost path for HTTP providers. The gateway and OpenRouter use it on error
  bodies (`gateway.py:679`, `openrouter.py:497`).
- The `pricing_model` setting (`plugins/transforms/llm/base.py:269`). The
  gateway, OpenRouter, Azure and Bedrock providers use it for post-call
  pricing.
- **The guard tests move; they are not deleted.** The tests that prove the
  kept pricing path never signs in or queries a provider, and that a cold
  import and cost collection stay offline, live in the estimate's test file
  (`tests/unit/plugins/transforms/llm/test_known_row_cost.py:1021-1075`,
  `:1136-1164`, `:1205-1287`). The docstring of
  `PROVIDERS_QUERIED_FOR_MODEL_INFO` (`core/llm_pricing.py:58-68`) names them
  as its upgrade gate. The removal moves them to a test file for the kept
  code and updates that docstring.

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
  (imports `:40-63`, `:90`; `_call_input_cost` `:1275`; `_known_cost_identity`,
  `_known_cost_encoding` and `known_row_cost` `:1518-1642`), and
  `plugins/transforms/llm/known_cost.py`;
- the validation hook and the cost collector in
  `web/execution/known_costs.py`;
- the public validation API's estimate: `KnownCostsUnavailableReason`,
  `KnownCostNodeState`, `KnownCostNode`, `KnownCostsReport` and the
  `known_costs` response field (`web/execution/schemas.py:19`, `:293-351`),
  the routes that return it (`web/execution/routes.py:92-93`, `:967-1001`),
  `validate_state_with_known_costs` (`web/execution/protocol.py:144-152`,
  `web/execution/service.py:164`, `:195`) and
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
  coverage, and the reason when unknown, then "shared" and "retries" lines.
- **Graph view:** a per-node badge where the estimate's cost block sits today
  (`web/frontend/src/components/inspector/GraphView.tsx`). It has three
  visibly different states: priced, usage only, and not reported.
- **Exports:** per-call records are the truth. A per-row-per-node summary
  record is added.
- Everywhere: a cell with no known amount shows its reason, never 0.

Sketch of a row view ("priced" is k of n billable calls with a known amount):

```
Row 1042: recorded external-service spend (a floor)
  node                  spend        priced            note
  classify (llm)        $0.00412     3 of 3 calls      reported by provider
  shield (guardrail)    no price     0 of 2 calls      usage: 14 policy units
  fetch (blob_fetch)    -            -                 not reported
  shared batch (x40)    $0.0310/40   1 call            shared, not allocated
  retries               $0.00090     1 call            included above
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
- Whether the Power Automate sink writes two rows per request (section 4.2).
- Which way the flush state is detected (section 6).
- Query shapes and indexes for the roll-ups. The batch rules in section 6
  are required.
