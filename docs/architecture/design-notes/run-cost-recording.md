# Run cost recording: "how much was that run"

Status: design only, for the 0.8.20 schema step. No code, schema or tests change
with this note. Building it waits until the schema step opens.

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
- 2026-11-28 (process): "they should use fable with brainstorming to get a high
  level concept and then run from there"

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
- Honest coverage on every surface, for example "money known for 3 of 13
  spending nodes; 412 of 430 billable calls priced".

### Non-goals

- Any figure before a run. The C1 pre-run estimate goes (section 9).
- Cost broken down inside a node: by query, by prompt part, or by field. The
  per-call fidelity kept here leaves room to add that later.
- Billing reconciliation, budgets, quotas or enforcement. This is a record,
  not a control.
- The composer's own model spend. It is a separate system with its own audit
  record.

### Anti-goals (it fails even if it works)

- A missing cost shown or summed as 0.
- A figure presented as "the run cost", a total or a bill. It is recorded
  external-service spend, and it is a floor.
- A price invented for a service the system has no price table for.
- Money stored twice (once per call and again per row), so that the two
  copies can drift.

## 2. What exists today (READ)

- **`calls` table** (`src/elspeth/core/landscape/schema.py:2387-2444`). Each
  external call has exactly one parent: a node state (transforms) or an
  operation (sources and sinks) (`:2435-2438`). Four nullable token columns
  hold `prompt_tokens`, `completion_tokens`, `cached_prompt_tokens` and
  `reasoning_tokens`. The comment at `:2421` reads "Missing provider usage is
  unknown, never zero". There is **no cost column**.
- **Cost exists only in the payload.** LLM calls already compute
  `provider_cost` with a provenance tag (`contracts/composer_llm_audit.py:53-63`):
  `not_available`, `response_usage.cost` (the provider or gateway reported
  it), `_hidden_params.response_cost` (the client library reported it), or
  `litellm.cost_per_token` (computed from a price table). The extraction is
  `core/llm_pricing.py:286`. For pipeline LLM calls the value is carried in
  `contracts/call_data.py` (`LLMCallResponse` / `LLMCallError`, about
  `:229-300`) and serialised into the response payload. That payload is
  optional retained evidence, not a queryable column.
- **Usage units for non-LLM services are not stored as data.** Guardrails
  report up to nine unit kinds (`plugins/transforms/aws/guardrails_client.py:41-53`).
  These are parsed into a typed value but land only in the retained payload.
- **Attribution paths:**
  - Node states are per token, with `attempt` (`schema.py:1593`), so retries
    are separate states.
  - Tokens carry `row_id` (`:879`). Fork and expand children inherit it.
    Aggregation's consumed tokens keep their own, and the synthetic batch
    result token reuses one of them (`core/landscape/run_status_projection.py:58-64`).
  - A batch has one `aggregation_state_id` for all its members
    (`schema.py:2562-2601`).
- **Surfaces that already read the token columns:** the exporter
  (`core/landscape/exporter.py:878`, `:1228`) and the web token view
  (`web/execution/service.py:1066-1074`).
- **Which plugins spend money:**
  - 13 of the 42 registered transforms call a metered or external service.
    The count was enumerated from the live plugin registry. They are `llm`,
    `rag_retrieval`, `azure_ai_search`, `azure_content_safety`,
    `azure_prompt_shield`, `azure_document_intelligence`,
    `azure_content_understanding`, `aws_bedrock_prompt_shield`,
    `aws_bedrock_content_safety`, `aws_textract_document_analysis`,
    `aws_textract_inline_analysis`, `web_scrape` and `blob_fetch`.
  - Some sources and sinks spend money too: the `llm` source, cloud storage,
    and the Dataverse and Power Automate connectors.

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

**Chosen: B.** This is the concept agent's recommendation, which the
coordinator accepted. It is the only shape that holds multi-unit usage
without a free-form blob, keeps money where the provider reported it, and
derives every total from one source of truth.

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
- `quantity_source`: `PROVIDER_REPORTED`, or `MEASURED_FROM_REQUEST` (we
  counted the pages or bytes we sent).

The four existing token columns stay authoritative for tokens. The exporter
and the web token view already read them. Usage lines carry only measures that
have no column. The Anthropic cache-write and cache-read counts become lines;
today they live only in the payload (`schema.py:2421-2422`).

### 4.2 Cost verdict (new columns on `calls`)

| column | meaning |
|---|---|
| `cost_status` | `REPORTED`, `COMPUTED`, `UNKNOWN`, `NOT_BILLABLE` or `NOT_INCURRED`. Not null. |
| `cost_amount`, `cost_currency` | Set only for `REPORTED` and `COMPUTED`. |
| `cost_source` | `PROVIDER_RESPONSE`, `CLIENT_LIBRARY` or `PRICE_TABLE`. |
| `price_table`, `price_table_version`, `priced_as` | Set only for `COMPUTED`. |
| `cost_unknown_reason` | Set only for `UNKNOWN`. A closed enum (below). |

- **`NOT_BILLABLE`** is for calls that carry no charge of their own: redirect
  hops (`contracts/enums.py:383`, `HTTP_REDIRECT`), polls of a long-running
  operation (INFERRED: each poll is its own call row; confirm when building),
  local filesystem calls, and **transport rows**.
  - The gateway and OpenRouter LLM providers write two rows per call. The
    shared HTTP client writes a raw `HTTP` transport row, and the provider
    then writes the logical `LLM` row
    (`plugins/transforms/llm/providers/gateway.py:537-541`).
  - The project rule already reads "transport rows never carry the charge"
    (`web/execution/service.py:1058-1060`). The charge therefore sits only on
    the `LLM` row, and the transport row is `NOT_BILLABLE`.
  - Nothing links the two rows, and nothing needs to. Because `NOT_BILLABLE`
    rows are left out of "k of n billable calls", the call count is not
    inflated, and no call is counted twice.
- **Currency.** No response parser reads a currency today (builder check:
  `llm_pricing.py`, `gateway.py` and `openrouter.py` were searched). The
  currency is therefore a fixed declaration per pricing route, held in code
  beside the price source and never parsed per call:
  - the bundled catalogue prices in US dollars (INFERRED from the library);
  - a provider-reported figure takes the unit that the route declares.
    Whether the gateway's and OpenRouter's reported figure is dollars or
    credits is settled by the build lane when it fills the route-to-currency
    table (section 11, question 2).
- **`NOT_INCURRED`** is for replayed calls, where no live call was made. They
  link to their original through `source_call_id` (`schema.py:2402`). The
  repository sets this status whatever the plugin passed, so a replay never
  double-counts (INFERRED as a rule; replay linkage was read for the
  guardrails client only). A verify-mode call is live and billed.
- **`cost_unknown_reason`** is one of: `PROVIDER_DID_NOT_REPORT`,
  `NO_PRICE_TABLE_FOR_SERVICE`, `MODEL_NOT_IN_PRICE_TABLE`,
  `PRICE_NOT_LOOKED_UP`, `USAGE_INCOMPLETE`, `FAILED_CALL_BILLING_UNKNOWN`,
  `RESPONSE_NOT_PARSED` or `PLUGIN_DOES_NOT_REPORT`.
- CHECK constraints tie the columns to the status, in the style of the
  existing `calls_has_parent` check.

**Mapping from today's tags.** The general record gets its own neutral enum
in `contracts/`; the composer type is left alone.
- `not_available` becomes `UNKNOWN`.
- `response_usage.cost` becomes `REPORTED` with source `PROVIDER_RESPONSE`.
- `_hidden_params.response_cost` becomes `COMPUTED` with source
  `CLIENT_LIBRARY` (INFERRED: the client library derives it from its own
  catalogue).
- `litellm.cost_per_token` becomes `COMPUTED` with source `PRICE_TABLE`.

**Price-table identity.** The only price table in the tree is the client
library's bundled model catalogue (`core/llm_pricing.py`), pinned only by a
dependency range. Nothing records which catalogue version priced a call. The
proposal is:
- `price_table` = the bundled catalogue.
- `price_table_version` = the installed library version.
- `priced_as` = the pricing model name, which is already carried.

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
  columns and its usage lines in one transaction. Audited clients reach these
  through one helper (`plugins/infrastructure/clients/base.py`). Some sources
  and sinks call the repository through the plugin context directly; the
  build inventories those sites.
- **No default.** `token_usage` defaults to unknown; `billing` is required.
  Every call site then makes a stated decision, and "forgot to report"
  becomes a type error, not a silent gap. This is the coordinator's call (open
  question 6).
- **Services behind the shared HTTP client need one more step.**
  - The problem: the HTTP client writes the call row itself
    (`plugins/infrastructure/clients/http.py:609-618`), before the transform
    parses the body. So the Azure services, search, `web_scrape` and
    `blob_fetch` cannot hand over billing afterwards.
  - The design: the caller passes a typed `BillingRule` with the request. It
    is either a fixed verdict (a poll is `NOT_BILLABLE`; a fetch records
    `BYTES_IN` measured by the client) or an owned parser that the client
    runs on the response before its single write.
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
    extraction (`core/llm_pricing.py:286`).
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
  answered from the Landscape, not from the live registry. It replaces C1's
  `known_row_cost()` hook (`plugins/infrastructure/base.py:1987`), which goes
  with the estimate.

## 6. Roll-up

Nothing above the call is stored. Every figure is a query over `calls`.

- **Row, by node.** Calls join node states, which join tokens, which give
  `row_id` (`schema.py:1589`, `:879`). The result is grouped by
  `(row_id, node_id)`. Each cell holds three things: the known amount, "k of
  n billable calls priced", and the unknown reasons.
- **Retries count.**
  - Every attempt is a separate state, and failed LLM calls already carry a
    cost (`contracts/call_data.py:284-286`).
  - Re-drives after a resume count too: the money was spent.
  - "Of which retries" is shown as a sub-figure.
- **Fork, expand and coalesce.** Children share the source row's `row_id`, so
  all branches sum to that row. A per-token view underneath shows the branch
  for anyone who wants it.
- **Batches are marked shared, not allocated.**
  - A batch's calls hang off one aggregation state but serve N rows.
  - Each member row shows the batch cost as "shared with N rows: X", outside
    that row's own total. An even split would be a made-up number. A surface
    may show "X / N" only as a labelled derived figure.
  - Caution: the batch result token reuses one member's `row_id`, so a naive
    join puts the whole batch on one row. The roll-up must first detect batch
    states through `batches.aggregation_state_id`.
- **Sources and sinks.** Operation calls have no row. They form a per-node
  run-overhead bucket. An LLM source lands here.
- **Run total.** Summed from calls, never from rows. The identity to test is:
  row-owned + shared + overhead = run total.
- **Coverage.** The denominator is the nodes that declared external spend.
  - Node level, for example: "money known for 3 of 13 spending nodes; usage
    only for 6; nothing reported for 4".
  - Call level, for example: "412 of 430 billable calls priced".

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
  (record that as a `REQUESTS` line);
- whether a timed-out or failed call was billed;
- storage, egress, tracing ingestion, or host compute;
- price changes after the run.

So the label on every surface is "recorded external-service spend (a floor)",
never "run cost". This matches the maintainer's own figure (paraphrase): the
system sees only part of the real cost, and the display must say so.

## 8. Schema (the 0.8.20 schema step)

- New table `call_usage`: a foreign key to `calls`, unique on
  `(call_id, line_index)`, and `quantity >= 0`.
- `calls`: the cost columns in section 4.2, plus consistency CHECKs.
- `nodes`: one `cost_reporting` column (the declaration).
- Exporter: new cost fields on call records and a `call_usage` record type.

**Old stores.** This change rides the 0.8.20 schema step and follows the
store's existing epoch rule (`core/landscape/schema.py:466-487`, currently
epoch 51). Under that rule, a populated store from an earlier epoch is
refused and must be deleted and recreated. So no pre-0.8.20 row ever needs a
cost status, `cost_status` can be NOT NULL, and no migration or backfill
path exists. If the 0.8.20 schema step adopts a different rule for keeping
old runs, `cost_status` gains a `NOT_RECORDED` member for those rows, and
the CHECKs admit it.

Upgrade-note lines:

- "The audit database schema changes. An audit database from an earlier
  release must be deleted and recreated; finish or export earlier runs
  first."
- "Each external call now records its reported usage and a cost status. A
  missing cost carries a reason and is never shown as zero."
- "Exports gain cost fields on call records and a usage record type."
- "The pre-run cost estimate is removed."

## 9. The C1 pre-run estimate: what goes, what stays

The estimate is removed by ruling (section 1). It is a separate build item.
That removal must **keep** the post-call pricing code that this design reuses.

**Keep (READ, `src/elspeth/core/llm_pricing.py`):**
- `provider_cost_from_response` (`:251`), `provider_cost_from_captured_usage`
  (`:286`), `calculate_missing_provider_cost` (`:631`) and
  `validated_provider_cost` (`:758`), with their private helpers. These
  produce today's per-call cost and its source tag.
- `resolution_signs_in` (`:44`), `model_info_queries_provider` (`:71`) and
  `_resolved_provider` (`:81`), with `PROVIDERS_QUERIED_FOR_MODEL_INFO`
  (`:58`). C1 added them, but the post-call
  `calculate_missing_provider_cost` now calls them: they stop a price lookup
  from authenticating or calling a provider's server. The composer's strict
  transport uses `resolution_signs_in` too
  (`web/composer/strict_transport.py:135-137`).
- `observe_http_provider_cost` in `plugins/llm/pricing.py:19`: the post-call
  cost path for HTTP providers. The gateway and OpenRouter use it on error
  bodies (found by the builder check).

**Order and ownership (the coordinator's call).** The estimate's removal
lands before this build. This build then adds the graph badge and the
per-node declaration in place of the removed pieces. The two cost systems
never ship side by side, because the intent is a single cost system.

**Goes with the estimate (READ):**
- `resolve_known_cost_identity`, `known_uncached_input_cost`,
  `resolve_tokenizer_model` and `KnownInputPricingError`, with the
  estimate-only catalogue helpers;
- the estimate types in `contracts/plugin_cost.py` and
  `contracts/known_cost_pricing.py`;
- the tokenizer module `core/known_cost_tokenizer.py`;
- the per-node `known_row_cost()` hook, which section 5's declaration
  replaces;
- the per-transform estimate in `plugins/transforms/llm/known_cost.py`;
- the validation hook and the cost collector in
  `web/execution/known_costs.py`;
- the graph view's cost block and its copy in
  `web/frontend/src/lib/knownCostCopy.ts`.

The new unknown reasons `MODEL_NOT_IN_PRICE_TABLE` and `PRICE_NOT_LOOKED_UP`
mirror names C1 already uses. They are redefined in the new neutral enum, not
imported from the estimate types.

## 10. Surfacing

- **Run result (CLI and API):** one line giving the known spend, the call
  coverage and the node coverage.
- **Row view:** a per-node table for the row showing the amount, the
  coverage, and the reason when unknown, then "shared" and "retries" lines.
- **Graph view:** a per-node badge where the estimate's cost block sits today
  (`web/frontend/src/components/inspector/GraphView.tsx`). It has three
  visibly different states: priced, usage only, and not reported.
- **Exports:** per-call records are the truth. A per-row-per-node summary
  record is added.
- Everywhere: a cell with no known amount shows its reason, never 0.

Sketch of a row view:

```
Row 1042: recorded external-service spend (a floor)
  node                  spend        covered           note
  classify (llm)        $0.00412     3 of 3 calls      reported by provider
  shield (guardrail)    no price     2 of 2 calls      usage: 14 policy units
  fetch (blob_fetch)    -            -                 not reported
  shared batch (x40)    $0.0310/40   1 call            shared, not allocated
  retries               $0.00090     1 call            included above
```

## 11. Questions for the maintainer (answered)

**Answered 2026-12-01: the recommendations below are adopted.** The
maintainer's ruling, 2026-12-01: "go with E's recommendations on all the cost
questions". Question 7 had already been answered on 2026-11-30: "stored cost
as well, we should bea ble to get that from the gateway or report what we did
get and what we didn't".

The route-to-currency table (question 2) is owned by the build lane. It
declares the currency of every pricing route in code, establishes whether the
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
5. **Fold the token columns into usage lines?** Recommend no for 0.8.20;
   revisit at the next schema break.
6. **A required `billing` argument with no default.** Recommend yes,
   accepting a one-time edit of every call site.
7. **Failed calls with no reported cost.** Recommend `UNKNOWN`, counted as
   unpriced, never assumed free.
8. **Per-line amounts.** Recommend none until a provider reports money per
   meter.
9. **What ships in 0.8.20.** The schema must land in the 0.8.20 schema step,
   but the surfaces could follow. Recommend 0.8.20 ships the record, the
   `billing` interface on every call site, exports, and the one-line
   run-result summary. The row view and the graph badge follow in the next
   release. The recording is the part that cannot be added later without
   another schema break.

Question 1 fixes the column types, and question 6 sets the size of the
build.

## 12. Left to the builder

- The exact enum members for `unit` and `meter`, settled per plugin from its
  response shapes.
- Whether each long-running-operation poll is its own call row (this decides
  where `NOT_BILLABLE` applies).
- The replay rule's reach beyond the guardrails client.
- The full list of sources and sinks that record calls through the plugin
  context directly.
- Query shapes and indexes for the roll-ups. The batch-state detection in
  section 6 is required.
