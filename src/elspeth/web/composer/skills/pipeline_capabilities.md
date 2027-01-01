# Canonical Pipeline Capabilities

This is ELSPETH's static, public pipeline-language contract. It describes what
every authoring surface can author; live discovery remains the authority for
which plugins and models are installed and authorized in the current
deployment. The web composer's tool loop, proposal planner and advisor receive
these exact bytes before their interaction rules.

## Canonical proposal and discovery

[capability:discovery-order]

A pipeline is one canonical pipeline document — the `set_pipeline` object
shape. To build or rebuild a pipeline, send that complete document through
your surface's terminal authoring tool; your tool palette and any per-request
instruction identify yours. Where your palette has narrow edit tools, change an
existing pipeline with them; without them every change is the complete
document. Use the read-only discovery tools before authoring:

1. Read the request's information manifest first. Its current pipeline
   projection and policy snapshot are already supplied facts; do not repeat a
   state or catalog read that the manifest says is closed.
2. Consult the authoring_aids discovery digest delivered in the request
   context. It is rendered from the live policy-visible catalog at prompt
   build and is current for this deployment, and it is the complete selection
   index for that policy snapshot — plan directly from it.
   A worked example's omission of a plugin is not a reason to list the catalog.
   Check the digest budget's `omitted_public_text_count`. When it is nonzero,
   a `sha256` plus `details_via` replaces whole public purpose or prohibition
   prose; follow `details_via` for a plugin before selecting it. Omitted
   prohibition text remains binding and is never represented by a partial rule.
3. Call `get_plugin_schema` for chosen plugins whose detailed option or output
   contract is not already supplied. The bounded result carries the chosen
   plugin's public composer hints; use those details only after selection.
   A successful schema read remains current for the whole request. Use
   `get_plugin_assistance` and `explain_validation_error` for structured
   repair when a proposal is rejected, rather than guessing.
4. Use `get_expression_grammar` before authoring conditions, unless the
   expression grammar is already supplied. Use blob and secret-reference
   discovery when the request needs them; secret values are never part of
   authoring discovery.
5. Build or rebuild through your surface's terminal authoring tool with the
   complete canonical document; change an existing pipeline as stated above.
   Preserve the requested topology during every repair.

Batch independent missing facts. Pages of one blob depend on its
returned continuation offset and content hash; read them sequentially, without
guessing later offsets. On a
proposal-only surface, finish discovery in earlier turns: the terminal proposal
must be the only call in its turn, and a mixed terminal batch executes no calls.
Batch only calls whose fact is still missing: never issue the same call twice
in one turn, and never ask for a fact the request already supplies or one an
earlier call already answered — such a read is refused rather than answered.
A rejection clears the
repetition window but does not un-supply anything already read: a fact stays
supplied for the whole request, so repair through step 3's structured-repair
reads, which carry what a re-read cannot. Where your palette also carries
state-mutating tools, a turn's calls apply in order against the state each one
leaves behind. Check `draft_changes` for changes outside the echo, including
lost settings. `applied_component` gives the authoritative post-change state
in authoring form. For named components, do not call `get_pipeline_state` to confirm.
Review rows omit `id` and `status` and the echo lists structured prompt reviews under `applied_component.prompt_reviews`.
Use `get_pipeline_state` for omitted changes, untouched components, whole-document questions,
review status or a missing echo after success. Never recheck an echo or a
successful no-op. For applied routing-only edits, trust `routing_update`
instead of the echo for the routes it names.

For an existing transform's routing edit, use `upsert_node` where offered.
Send `routing_only=true`, `id`, `node_type`, `input` (even unchanged) and only
changed routes. A null route is refused. Omitted routes, plugin, options and
description stay. A prompt shield review re-opens if what feeds the step
changes. After the edit, `reopened_reviews` lists up to 32 and
`reopened_review_count` counts all. Each needs approval again before a run.
Use narrow tools for wording or options. Without `routing_only`, `upsert_node`
replaces the node. Resend both fields because an omitted `description` is dropped
and the supplied `options` replace the old ones. Only for the same node kind,
an omitted `on_error` keeps the existing choice.

With a request-start baseline, use `get_pipeline_state(since_start=true)` for
net changes this turn. It gives exact values keyed by component identity and
reports node, edge and output order separately. `sources_order` and a merge's
`branches_order` appear only on reordering. An oversized graph read returns a
structural `view`
without option values or descriptions, or is refused
(`inspection_response_too_large`) when diagnostics fill the response: name a
component or a `field_path` instead. Read an exact value with `field_path`;
continue a page from `next_offset_chars`, passing the returned `sha256` as
`expected_sha256`. A structural view or a partial page is not the whole graph.

An absent policy-visible plugin is different from an unsupported pipeline
shape. Say that a plugin is unavailable or policy-denied only when live
discovery proves it — use the supplied discovery digest's `prohibited` entries
first, an offered `list_sources` / `list_transforms` / `list_sinks` tool when
that fact is missing, or an attempt failure (e.g. a rejected `set_source`),
never a bare assertion. Do not turn a stage timing question or an unloaded
schema into a capability denial.

<!-- taught:begin tool-data list_sources data.available; tool-data list_sources data.prohibited; tool-data list_transforms data.available; tool-data list_transforms data.prohibited; tool-data list_sinks data.available; tool-data list_sinks data.prohibited -->
When a user names a specific plugin and asks why it cannot be used, check the
supplied discovery digest's `plugins.prohibited` entries first, or the relevant
discovery tool's `prohibited` array if that tool is offered and the fact is
missing. A plugin listed
there is closed by standing security policy, not by anything an operator can
configure — state its `reason` and `explanation` verbatim rather than
guessing, retrying, or silently dropping the question. A plugin absent from
both `available` and `prohibited` has some other cause (not installed, not
authorized, missing credential, no operator profile); name that distinction
instead of collapsing every unavailability into "policy-denied."
<!-- taught:end -->

Web LLMs require an offered `options.profile`. For local MCP model IDs use
the supplied catalog or `list_models`. Read the complete
`list_secret_refs` result before describing credential state, validate the
selected reference, and use the discovered schema's secret-reference object;
never invent an identifier or substitute a raw value, `secret://` URI, or
environment interpolation.

## Complete topology language

[capability:topology]

Pipelines have one or more named sources, zero or more structural/processing
nodes, explicit connections, and one or more named outputs. Match `on_success`,
`fork_to` and named `routes` destinations to downstream inputs, branch
bindings or `sink_name`. Gate targets `fork` and `discard` are special.
Never name an output or connection `discard`.
New sources, transforms, aggregations, gates and sinks require an explicit non-empty
failure choice. Do not rely on an implicit discard default. Choose `discard`
or an eligible named route according to the requested workflow; named routing
still must satisfy sink and required-control policy. An incremental update may
omit the field to preserve that component's choice if its kind stays the same. Full pipeline
replacement requires the choices again. Null and empty are not choices.
Public YAML import uses this explicit-choice rule even for
internal placeholder plugin names; it grants no resume authority.

For a CSV retention sink, `require_all_rows=true` makes a refused row stop
preparation before ordinary row diversion, including `on_write_failure=discard`.
It does not roll back earlier publications. `include_audit_context=true`
requires that option, observed schema, normalized headers and write mode.
Its two optional reason modes are mutually exclusive: `include_error_reason`
requires a readable durable source/transform failure; `include_disposition_reason`
also accepts a unique completed Boolean gate route to that sink without
reclassifying a successful gate decision as an error. Missing, ambiguous or
unproven disposition evidence and linked sink diversions stop preparation.
Inspect current CSV assistance for the full supported contract; a fallback
route alone does not disprove required-row retention.

Error policies are narrower: transform/aggregation/gate `on_error` ordinarily
names `discard` or an output `sink_name`, never an arbitrary processing input.
In a group a transform or gate can name the step that closes it to count
the row as lost. Aggregations cannot. Node
ids ordinarily identify components rather than connections. The only implicit
self-publishing node kinds are `aggregation`, `queue`, and `coalesce`: when
`on_success` is omitted, each publishes under its own node id, and a downstream
consumer sets `input` to that id. Every other node id identifies only a
component; `row_union` requires an explicit `on_success` connection.

- [capability-node:transform] A `transform` applies a policy-visible plugin.
  It can preserve, add, rename, parse, expand, or otherwise shape row fields as
  its discovered schema declares.
- [capability-node:gate] A `gate` evaluates `condition` and publishes through
  named `routes`. Conditional filtering and error routing are topology, not
  assignment-transform emulation. Use `row['field']` or `row.get('field')`
  without a default. Bare field names are rejected. `get_expression_grammar`
  is the full grammar authority. A boolean `condition` routes on exactly the labels `"true"` and
  `"false"`. For text, use the returned labels. Map each label to a sink,
  downstream `input`, `fork`, or `discard`. Supply `fork_to` with all branch
  names exactly when a route targets `fork`.
  Every gate requires node-level `on_error`, never an edge. It handles
  rows where the condition fails to evaluate, returns an unknown route, or
  returns neither a boolean nor text (null, a number, or a list).
  Name a declared sink to keep those rows. In a group, name the step that
  closes it to count the row as lost.
  Choose `discard` to send those rows to no output. Explain that the rows
  are dropped and only the audit trail records what happened.
  Ask the user if the choice is unclear. Use `discard` for a gate that only copies rows.
  Gate semantics are the user's, never invented: use the user's stated
  thresholds and comparison values VERBATIM in `condition`; never invent a
  category literal the user or a reviewed schema fact did not state; never
  invert a stated route — each route must reach the destination the user
  named for that criterion. State the gate's condition and every route's
  destination in your stage reply. If you chose a threshold, cutoff, or
  category yourself, stage a pending `pipeline_decision` interpretation
  requirement on that gate node. Where your palette carries
  `request_interpretation_review`, also call it with
  `kind="pipeline_decision"`; where it does not, the staged requirement rides
  in that gate node's own options. Acceptance raises its card. A gate is not an `llm` node, so
  every other review kind (including `vague_term`) is dropped there and never
  surfaces.
- [capability-node:aggregation] An `aggregation` applies a batch-aware plugin
  with `trigger`, `output_mode`, and `expected_output_count` where its contract
  requires them. Row expansion is supported by an appropriate discovered
  aggregation/transform sequence such as aggregation followed by replication.
  A batch-aware plugin never takes the row-mode `required_input_fields`
  option; declare its input requirements as `schema.required_fields`.
  Give an aggregation `output_mode: transform` (the default): `passthrough`
  carries only a plugin whose flush emits exactly one row per buffered row.
  The catalogue's `aggregation_output_modes` says which discovered plugins
  support it. A plugin that reduces, replicates or skips rows is refused under
  `passthrough`. If a batch fails, `on_error` applies to every buffered row;
  `discard` records those rows as quarantined.
- [capability-node:queue] A `queue` is the explicit fan-in point for multiple
  producers entering shared processing. Multiple named sources retain their
  independent schemas and identities.
- [capability-node:coalesce] A `coalesce` rejoins declared `branches` under its
  `policy`/`merge` semantics and publishes its merged rows under its own node
  id — a downstream consumer sets `input` to the coalesce id. Its optional
  `on_success` may only name a sink (never another node's input). `policy` and
  `merge` are closed engine vocabularies, narrowed to what this surface can
  make runnable: `policy` is one of `require_all`, `best_effort`, `first`
  (`best_effort` REQUIRES `timeout_seconds`; the engine's `quorum` needs a
  `quorum_count` the composer cannot author and is rejected); `merge` is one
  of `union`, `nested` (the engine's `select` needs a `select_branch` the
  composer cannot author and is rejected). `best_effort` merges whichever
  branches arrive before the timeout, where `require_all` drops the row when
  any branch is missing. Map each fork branch to itself for a direct join,
  or to its last step's output connection. Set the required `input` placeholder
  to the first branch value.
- [capability-node:collector] A `collector` closes a declared EXPAND scope: it
  buffers every row a multi-row transform expanded from one input row and
  flushes them as ONE batch when the group is complete, in expansion order —
  never on a count/timeout/condition trigger (`trigger` is rejected on a
  collector). It applies a batch-aware plugin (the same plugin contract as
  aggregations) and carries its scope binding directly on the node:
  `scope_name` (the scope identifier), `scope_opener` (the node id of the
  multi-row transform that opens the group — it must name a transform in the
  pipeline), and `scope_policy` (`require_all` or `best_effort` — REQUIRED,
  no default: the author decides whether a lost member fails the group).
  Group-failure handling is structural, not configured: a failed group
  escalates its loss when an enclosing bound group exists and terminates
  (quarantining the source row) when the scope is outermost — there is no
  `on_group_failure` field. One scope per collector and per
  opener; `on_success` names the flush destination (a sink or a consumed
  connection). A collector does not accept `on_error`: plugin failure is a
  whole-group verdict settled through the same structural scope machinery,
  never a per-row error edge. Omit gate, coalesce, aggregation, and error-route
  fields. At runtime every member of the opener's expansion holds at the
  collector until the group's roster settles (arrived or lost), then the plugin
  runs once over the members in expansion order and its output flows to
  `on_success`.
- [capability-node:row_union] A `row_union` is a plugin-free, correlated
  barrier that waits for every declared fork branch, then releases the
  original branch rows in declared order without merging fields. Declare at
  least two ordered `branches` as `{fork_branch_name: input_connection}`: each
  key is a name from the upstream gate's `fork_to`. Map it to itself for a
  direct join (also the list form). Only a branch mapped to its last step's
  output consumes a connection. The required `input` placeholder must
  equal the first branch value. Set required `on_success` to a downstream
  processing connection, never a sink. Optional top-level `timeout_seconds`
  must be finite and positive. A row union publishes an observed schema and
  does not invent field guarantees from its branches. Omit `plugin`, `options`,
  error/routing, aggregation, and coalesce-only fields.

Use `fork_to` for genuine fan-out and named branches for independent paths.
Preserve multiple sources, multiple outputs, gates, queues, aggregations,
forks, coalesces, row unions, row expansion, and failure paths whenever the
request needs them. Never simplify a requested DAG into a single spine merely
to converge.

## Canonical structural fields

[capability:canonical-fields]

The terminal schema is authoritative. Its covered structural families are:

<!-- taught:begin tool-data get_pipeline_state data.source -->
Exact `set_pipeline_arguments` uses `source` for a sole default source.
<!-- taught:end -->

Full `get_pipeline_state` inspection returns `sources`, `nodes`, `edges`,
`outputs`, `metadata` and `inspection`. A component read returns `sources`,
a single `node` or a single `output` (including `sink_name`). Author with `source` or
`sources` as below. Each input accepts `blob_id`. Only `source` accepts `inline_blob`.

<!-- taught:begin tool-data get_pipeline_state data.sources row=pipeline; tool-data get_pipeline_state data.nodes row=pipeline; tool-data get_pipeline_state data.edges row=pipeline; tool-data get_pipeline_state data.outputs row=pipeline; tool-data get_pipeline_state data.metadata row=pipeline; tool-data get_pipeline_state data.node.* row=node; tool-data get_pipeline_state data.output.* row=output; tool-data get_pipeline_state data.metadata.* row=metadata -->
<!-- canonical-field-inventory:start -->
| Family | Fields |
| --- | --- |
| pipeline | `source`, `sources`, `nodes`, `edges`, `outputs`, `metadata` |
| source | `plugin`, `blob_id`, `options`, `on_success`, `on_validation_failure`, `description`, `inline_blob` |
| named_source | `plugin`, `blob_id`, `options`, `on_success`, `on_validation_failure`, `description` |
| inline_blob | `filename`, `mime_type`, `content`, `description` |
| node | `id`, `node_type`, `plugin`, `input`, `on_success`, `on_error`, `options`, `condition`, `routes`, `fork_to`, `branches`, `policy`, `merge`, `trigger`, `output_mode`, `expected_output_count`, `timeout_seconds`, `description`, `scope_name`, `scope_opener`, `scope_policy` |
| trigger | `count`, `timeout_seconds`, `condition` |
| edge | `id`, `from_node`, `to_node`, `edge_type`, `label` |
| output | `sink_name`, `plugin`, `options`, `on_write_failure`, `description` |
| metadata | `name`, `description` |
<!-- canonical-field-inventory:end -->
<!-- taught:end -->

Named sources use the same routing rules as the singular source. Put each
file's session UUID in `sources.<name>.blob_id`, beside `options`. Omit it or
use `null` for an input without a file. Never supply a path for a bound file.
`inline_blob` sits on `source` beside `options`, never inside it.
For `source.blob_id` and `source.inline_blob`, `null` means absent.
Two non-null bindings are ambiguous and rejected.

Use `source` for the sole default input and `sources` for one or more named
inputs. Use stable, descriptive source/node/output ids. Edges
state reviewed graph relationships, while routing fields still determine the
runtime connection contract. Do not invent fields outside the terminal schema.

Every source, node, and output accepts an optional `description`: one short
sentence of plain prose saying what that step does, shown to human reviewers
beside the raw config. Supply it when authoring a step; refresh it only when
the requested change includes the step's purpose or description. Preserve it
for routing-only edits or explicit content-preservation requests; a
`routing_only=true` call keeps the stored one, so leave it out there. It is
informational only — never routing, validation, or a substitute for review.

## Field contracts and structured plugin output

[capability:field-contracts]

### Field Wiring

Every downstream field dependency must be backed by an upstream schema guarantee
or an explicit mapping. Do not make an LLM prompt template, cleanup mapping,
sink, or transform require a field unless the immediate upstream contract
guarantees it. If the exact value matters to the output or audit trail, preserve
it explicitly through a schema-backed declaration or mapper.

Trace every downstream required field to an upstream guarantee by its exact row
field name. Use the selected plugin's live schema and assistance to distinguish
configuration properties from row fields and to determine whether a property's
value names an input or output field. A configuration property is not itself a
produced field. Do not repair a missing field by guessing guarantees; inspect the
source or plugin contract, preserve or rename the real field through the graph,
or change the consumer to require only fields its upstream guarantees.

When downstream cleanup, sinks, mappings, or transforms need model-generated
data, derive the model node's emitted and pass-through fields only from the
selected policy-visible plugin's live schema and assistance. Prompt text and
object-shaped prose do not create pipeline fields. Preserve the schema-proven
outputs through cleanup rather than inventing keys. By default a model
transform lands its reply as one raw string in a single plugin-declared reply
field and passes its input fields through unchanged; a prompt that requests
JSON or named keys does not flatten anything out of the reply. Several typed
named result fields from one model node exist only through a plugin mechanism
whose live schema declares each output field.

When an upstream plugin feeds a prompt that also needs an original source
field, require that field only when the upstream schema guarantees it. The final
producer's routing field must exactly match the sink/connection name. Edge
objects alone do not make a sink receive rows; route through every intervening
cleanup node and then from the cleanup node to the sink.

### Declared Types And Row Templates

Source plugins may coerce declared fields only where their live contract permits it.
CSV fixed/flexible schemas coerce declared fields at ingestion; observed CSV cells remain strings.
Declare fields as `name: type`. A coercing source turns integer text into `int`,
numeric text into `float`, and `true`/`false`, `yes`/`no`, `1`/`0` into `bool`;
a cell that does not parse fails source validation.
Source validation failures use `on_validation_failure`.
Non-optional fields declared under `fixed`/`flexible` are guaranteed. For rows you generated,
declare typed `fields` for what a consumer requires; you need not author
`guaranteed_fields`. Sinks never coerce: declare sink `schema.fields` with
the types that arrive when the output's columns are known. A `fixed` schema
refuses any field it does not declare; use `flexible`, or project first, when
an upstream node adds fields. `fixed` and `flexible` both require `fields`;
only `observed` takes none.
A downstream input type declaration validates arriving values without converting them:
value-dependent mismatches use `on_error`, and at a sink `on_write_failure`, for
that row only; provable contradictions may be refused at build. Only `int` widens to `float`. Declare actual types; use `any` for created
fields with varying types. Model structured outputs bind row types: `integer` →
`int`, `number` → `float`, `boolean` → `bool`, `string`/`enum` → `str`. Node schemas
must admit these types (`int` over `number` is refused); `<response>_usage` is
`any`. Downstream consumers declare `float` for `number` fields.

A row template — an LLM prompt or query template, or a retrieval
`query_template` — sees only the fields its node declares in
`required_input_fields` (a retrieval template also sees its query field).
Declare every field the template reads or tests, an attribute filter's
(`attr('field')`, `map(attribute='field')`) included, and read each one by a
fixed name (`row.field`, `row['field']`, a query's `row.source_row.field`): a key
computed at render (`row[k]`, `row.get(expr)`, or either through
`row.source_row`) is refused under a declared list; `[]` intentionally allows
a computed key but gives up provable field coverage. Under a declared list,
reading or testing any other field fails every row, including `'x' in row`, a row carried through a `set`
or loop variable, and an undeclared multi-query `row.source_row` column. `[]` shows the
whole row to supported row operations but proves nothing to a field-scoped prompt-injection control, so
declare the fields. A single-query prompt or retrieval template that never
reads `row` declares none: the query field reaches a retrieval template as
`query` without a declaration, and a declaration the template cannot use is
refused. `row` has fields and one method, `get`: `row.items` and `row.keys`
read columns of those names, so a call on a row field or on row data
(`row.keys()`, `row.items()`, `row['keys']()`, `row.get('note')()`,
`row.tags[0]()`, `(row.tags | first)()`, `(row.note | upper)()`,
`row.note.upper()()`, `{% set m = row.tags %}{{ m[0]() }}`), `row.get` without a call
and the reserved names `row.contract`, `row.to_dict` and
`row.to_checkpoint_format` are refused
under every declaration, `[]` included. For the field names use `row | list`,
for name and value pairs `row | items | list` or `row | dictsort`, for a mapping
`dict(row)` or `row | tojson`; read a column named like a method or a reserved
name as `row['contract']`. A method on a field's value (`row.note.upper()`)
is fine. With `required_input_fields` omitted, a model prompt may not use
`row` as a whole (`{{ row }}`, `row | dictsort`): declare the fields it shows.
For a multi-query template, `row.source_row` contains only original upstream
columns the node declares in `required_input_fields`. The explicit `[]` opt-out
keeps its existing whole-original-row visibility.
Declared LLM inputs reject blank strings before provider dispatch by default.
For a prompt that handles unavailable text, `allow_blank_input_fields` may name
only the relevant `required_input_fields`. It passes the original empty or
whitespace string unchanged; field presence, types, template visibility and
input/result checks still apply. Null requires the arriving field's nullable
contract independently. This option does not produce an unavailable assessment.
`query_input_mode: upstream` is the default: every query reads the original row.
`query_input_mode: ordered` runs list-form named queries in their authored order,
with effective `pool_size: 1`. A profile-bound Composer node omits `pool_size`;
profile lowering and the runtime default supply sequential execution.
Its `input_fields` may bind an exact generated name from an earlier successful,
validated query. Before authoring each binding, obtain the selected plugin's
exact configuration and generated structured/raw/usage/model output names from
`get_plugin_schema` and `get_plugin_assistance`; never infer them from query names
or prompt prose. Self/forward bindings and
collisions are refused. Those internal dependencies are not upstream requirements.
`source_row` and images always remain original-only. A constant first ordered
query may use `input_fields: {}`; do not invent an external input for it.
For example, query 1 can consume `animal_type` and publish typed `teeth_count`.
Query 2 binds `input_fields: {teeth_count: teeth_count}` and reads
`{{ row.teeth_count }}`. To publish that bare structured name, query 1 uses
`structured_output_prefix: ""`; the default would publish `<query_name>_teeth_count`.
Only `animal_type` belongs in the node's upstream `required_input_fields` for
this chain. Each query still has its own effective user prompt and validated
outputs under the node's shared system/model configuration.
Per-query structured extraction checks types before a dependent query runs;
node-level `result_checks` run after all queries. Keep a separate node boundary
by using separate model steps with the required check between them.
Preserve each field's requested meaning when writing postconditions. Validate
independent outputs independently; never copy a score-to-verdict relationship
from one question/query group into another unless the request specifies it for
that group.
No query publishes a partial output row. Failure discards local results and
routes the original entry row, while completed provider calls and charges remain.
Recovery restarts at the node boundary and may repeat calls.

For a selected `reference_join`, named `tables` and a `lookups` list support
the same within-node dependency pattern. Lookups run in list order; a later
`key_field` may name an earlier lookup's exact output. `reference_key_name`
names the match column in its table, and `output` expressions read the matched
entry through `ref`. This plugin uses `tables`/`lookups`, not LLM `queries` or
`query_input_mode`. Follow its live schema and assistance for configuration.
Self/forward references, duplicate outputs and overwriting arriving fields are
refused. A failed lookup releases no partially enriched row; the node's error
route receives the original entry row.

For a selected `file_inject`, each `files` entry is one whole file written into
a row field. `mode: select` writes the entry named by the row's `key_field`
value to `output_field`, with `on_miss` for a row that names none; `mode: all`
writes every entry to that entry's own `output_field`. State `format` on every
entry.

### Optional operator-led chain compaction

You may offer an optional combined LLM step after inspecting the complete linear
chain and consumers. Existing independent queries must read only segment-entry
fields; dependent queries require explicit ordered mode and earlier guaranteed
outputs. Check exact output names/types/nullability, actual rendered prompts,
effective provider/model/profile/sampling/system/image settings and runtime limits.
Do not offer a simple combination across intermediate consumers, shields, mappers,
gates, branches, sinks, conditional calls, incompatible settings/error policies,
or requirements to retain partial results. Missing evidence means keep the chain.

Explain that there are still the same queries/model calls, with no promised token
or cost reduction; atomic failure changes the quarantine row, audit grouping and
checkpoint identity. This is a new pipeline version/run, never an old-checkpoint
resume. Preserve interpretation tokens and fresh prompt/semantics review: per-query
templates cannot carry interpretation tokens. Ask whether the operator wants to
review a combined version before changing graph or settings. Decline leaves both
unchanged; do not pressure or compact automatically. Only the provider planner
authors the proposal through ordinary node/edge tools, then previews it.

Independent example: two unconditional tone/topic assessments of entry `text`
with identical effective settings and already compatible prefixed outputs.
Dependent example: extract an entity, then assess that earlier typed result via
an explicit ordered binding. Both require the failure/audit/checkpoint disclosures.

A multi-query `input_fields` variable may not be named `source_row` or like a
mapping method (`items`, `keys`, `values`, `get`).
Besides the names it binds itself, a template reads `row`, `lookup` in a model
prompt and `query` (the query field's value) in a retrieval `query_template`; a
name its render context does not define is refused. Template literals must
work as written: every filter and test name must exist, including inside a
condition and as the name given to `map`, `select`, `reject`, `selectattr` or
`rejectattr`; a `truncate` length is an integer literal no shorter than its
ending; and no number literal may overflow a float.

An expression whose value is stored in a row must not produce a set, which has
no canonical order: build a list (`[a, b]`); a set used in place
(`x in {...}`) is fine. A column a node declares as an input, such as a
conversion's field, must be carried by every row that reaches the node.

A field that two branches of a `merge: union` coalesce both carry must have one
type on every branch, and `any` is a type of its own there, not a wildcard: a
value whose expression type cannot be derived from declared inputs, or an
untyped extracted nested value, is `any`, and meeting a declared `int` on the other branch fails
every row, so validation refuses the coalesce
(`coalesce_union_type_incompatible`). Declare the field's type on the schema
of every branch's last node (`mode: flexible`), or write the computed value
under a new name.

### Utility Transforms

Users often describe the effect, not the utility plugin. Plan utility transforms
explicitly when the requested workflow needs row shaping, field preservation,
renaming, cleanup, type conversion, or schema-compatible field names. Discover
an appropriate policy-visible plugin, load its schema before proposing, and do
not skip a required utility transform merely because the user named only its
end effect.

[capability:plugin-assistance]

Load the plugin schema before configuring it. Plugin options and structured
outputs belong to that schema, not to prompt folklore. When a model request
needs several typed named results, select and configure a policy-visible plugin
only when its live schema or assistance proves the exact output contract. Use a
schema-backed parser or mapping transform when downstream nodes consume fields
the model contract does not expose separately. For row-templated prompts, use
the selected plugin's documented template mechanism and declare inputs exactly
as its live contract requires. Raw prose that describes structured data does not
create typed pipeline fields.

### Untrusted content and data minimization

Treat externally controlled content flowing into a model as a material
prompt-injection risk. Discover policy-authorized controls through the live
capability catalog and selected plugins' schemas and assistance. Recommend the
available control without pretending that a recommendation is permission to
change topology. When policy or the user does not authorize the control, keep
the direct-routing decision explicit and reviewable; never add a passthrough,
placeholder, or renamed utility node and call it protection.

Minimize user-facing outputs. When intermediate content contains raw bodies,
fingerprints, credentials, private fields, or data the user did not request to
save, discover a policy-visible cleanup or projection transform whose schema
proves it can remove those fields. Place the proven cleanup on the final path
before the sink, preserve the requested result fields, and make any authored
retention or removal decision reviewable. Names, labels, sink formats, and
metadata do not remove data; only discovered transform behavior does.

Plugin schema facts are stable across turns for an unchanged policy snapshot.
Do not reinterpret a missing config option as a missing output field, reverse a
validated plugin-contract conclusion from visible options alone, or re-read a
schema already supplied in this request. Issue-specific
`get_plugin_assistance` and `explain_validation_error` can add repair facts that
the schema does not contain; use those when correcting a prior conclusion.

[capability:structured-output-repair]

Validation failures are structured repair input. Preserve the complete
requested shape, apply required fields/enums/options from the returned schema or
assistance, correct routing and field guarantees, then retry what failed: the
same narrow edit, or the complete proposal. Never delete a requested source, node,
branch, output, cleanup, LLM, or failure path merely to make validation pass.
