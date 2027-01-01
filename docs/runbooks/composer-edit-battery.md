# Composer edit battery

Use this runbook to measure whether the Composer can make a long series of
small edits to a very large graph, in a row, through ordinary chat. The
measure is "longest run in a row: K of N". Gold is a complete attempt: every
applicable edit judged and passed in one attempt, with at least 50 applicable
edits, that leaves the graph as it found it. Each passing edit completed,
made exactly the change asked for, changed nothing else, used one of its
acceptable editing tools when required, and passed even if the session's history
was shed to fit the context budget. An incomplete attempt, an attempt with any
failed edit (`--keep-going` included), a plan with fewer than 50 applicable
edits, or an attempt that leaves any difference in the graph is never gold.

Written 2026-11-20 for the 0.8.16 release. The tool is
`scripts/staging/composer_edit_battery.py`. The two general edit plans ship in
`scripts/staging/edit_plans/`:

| Plan | For | Edits |
| --- | --- | --- |
| `composer_gold_50.json` (default) | A graph whose prompts are all held in files | 61 required, plus 5 optional (2 need a csv source without `skip_rows`, 3 need two server secrets) |
| `composer_mixed_50.json` | A graph with an inline prompt and a prompt in a file | 58 required (the 8 `max_tokens`/`temperature` edits are skipped on a profile-bound step), plus 4 optional |

Both plans leave the graph as found.

The default plan is the very-large-graph test: run it on the
[acceptance fixture](#large-graph-fixture). It uses 21 of the 22 editing tools;
the next section says what they do. The mixed plan is the older, narrower
one.

A third plan, `composer_file_bindings.json`, measures connecting and
reconnecting files rather than a long run of edits; it is described under
[File-binding plan](#file-binding-plan). A fourth, `composer_prompt_edits_50.json`,
measures changing prompt wording by chat in prompts held in files on the 30-step
acceptance fixture; see [Prompt-wording plan](#prompt-wording-plan).

## What the default plan covers

The edits change the existing line of the graph, change a prompt held in a
file, build a side branch beside the line and take it down again, and then
put everything back. The side branch is where most tools and component kinds
are used:

- sources: one file, several files (`blob_rows`), a source written by a
  model, two sources joined in a queue, a source pointed at another file;
- steps: a transform, an LLM step with its prompt in the step, an aggregation
  with a trigger, a gate with two routes;
- connections: labelled, and an error connection removed;
- session files: written, changed and deleted by the Composer;
- outputs: JSON Lines, and a database whose address is a server secret that is
  then switched to another.

15 of the 21 tools are needed: an edit cannot pass without them. For the other
six (`change_substring`, `patch_node_options`, `patch_output_options`,
`patch_source_options`, `splice_transform`, `wire_secret_ref`) another tool can
make the same right change, so an edit accepts either, and a gold run may
leave some of them unused. The summary's `tool_coverage` says which were used.
`wire_secret_ref` comes into use only with the secret edits. `set_pipeline`
rebuilds the whole pipeline, which is never a small edit, so the plan forbids
it. The `plan` action prints the same lists.

`tests/unit/scripts/staging/test_gold_plan_real_server.py` runs the whole
plan against the real app and its tools, with a scripted planner in place of
the model, on a small graph. Run it after any change to a Composer tool, a
plugin the plan uses or the plan itself. It shows that every edit can be made
and is judged correctly, at no cost. It does not measure a model.

## Before you start

With `--execute`, edits and cleanup send chat and pipeline context to the
configured model provider at the provider account’s expense. Check the budget
and use approved test data. Keep session records and local results private
(`umask 077`). Planning and dry runs make no paid calls.

- The server must offer the plugins the plan adds. For new components named
  in applicable edits' expectations, the battery checks `GET /api/catalog/policy`
  before any paid call. It refuses to start if one of those plugins is missing.
  Beyond the plugins every server offers, the default plan needs
  `transform:truncate`, `transform:passthrough` and `source:blob_rows` in
  `ELSPETH_WEB__PLUGIN_ALLOWLIST`.
- For the three database edits, also allow `sink:database`, and set up two
  server secrets that each hold a database address: name both in
  `ELSPETH_WEB__SERVER_SECRET_ALLOWLIST`, and give each a rule in
  `ELSPETH_WEB__SECRET_WIRING_ALLOWLIST` with `component_type` `sink`, `plugin`
  `database` and `option_key` `url`. Then pass
  `--target first_secret=NAME --target second_secret=NAME`. The battery never
  runs the pipeline, so nothing connects to the database. Without the two
  flags the three edits are skipped, and gold is still in reach.

- The session must be in `auto_commit` trust mode. In `explicit_approve`
  each edit becomes a proposal waiting for the user to accept it. The battery
  does not accept proposals on the user's behalf, so it refuses to start and
  says so. Switch the session to auto-commit in the Composer first.
- The session must hold no file with the name of one the default plan uploads
  (`orders_a.csv`, `notes_a.txt` and so on). `cleanup` deletes the ones an
  earlier attempt left.
- The graph must hold no leftovers of an earlier attempt: no `battery_*`
  source, step or output, no battery marker sentence in a prompt, and no pipeline
  name starting "Battery check". A new attempt refuses to start on such a
  graph and names what it found. Use `cleanup` (below).

## What a run does

The battery reads the session's graph and resolves the plan's roles on it.
Before sending each edit it checks that the requested changes do not
already hold on the live graph. An `unchanged` expectation must already hold.
An edit whose change already holds is a plan
or precondition error: it is recorded as a failure (`not_sent`) and never
sent. Otherwise it sends the edit as a normal
`POST /api/sessions/{id}/messages` turn, answered by the configured provider,
and waits for the turn to finish. It never writes the graph itself.

A turn's evidence rows can be stored after the operation reports
`completed`. The battery therefore checks the turn's rows up to six times,
`--poll-seconds` apart, until two consecutive checks see the same row count
and both include the provider audit. Evidence that does not settle within that bound fails the
edit (`evidence_not_settled_after_6_reads`).

After every turn it records one JSON verdict (`edit_result`):

| Check | Meaning |
| --- | --- |
| completed | The operation finished `completed` and at least one provider call succeeded |
| expected change | Each of the edit's expectations holds on the new graph |
| nothing else changed | Every difference from the previous graph is covered by an expectation, the edit's `may_change` prefixes, or edges touching its `edges_touching` components. Fields the server writes itself are allowed by name and listed in `server_written` (below). The existing description of a component an expectation's pointer targets may be rewritten, so it can stay true when the edit changes a fact it names; that is reported as `own_description_corrected:` in `warnings`. A description added or removed there, any other component's description, the pipeline metadata, and every option and route stay strict |
| session files | An edit that asks for a session file by name may add, change or delete files of that name only; any other change is `other_file_changed:` with the file's id |
| validation | No validation error appeared that was not there before |
| tools | At least one of the edit's `tools_any` and every one of its `tools_all` was used. A forbidden tool (`set_pipeline`) called and not rejected fails the edit, whatever its stamp |
| warnings | Tool calls the server rejected inside the turn. On a passing edit they were corrected; they do not fail it. Also `new_component_described:` (the model gave a step or output it created a description; a queue keeps its description in its options) and `new_output_path_placed:` (a new output's path ends with the asked file name but is not that bare name, as when the server writes it into the session's output folder) |
| history shed | Whether any call in the turn left out history or stubbed tool results, and what was newly shed |
| timing | Wall, span, provider and server time; provider-call and tool-call counts (below) |

Fields the server writes, allowed by name and reported as `server_written`:

- a node's `options.interpretation_requirements` (review requirement rows)
  and `options.approved_prompt_artifact_hash`, and a source's
  `options.interpretation_requirements` and `options.source_authoring`, but
  only on a component the edit names (in an expectation pointer, a chain, a
  new or renamed step, `may_change` or `edges_touching`) or on the node whose
  review card the edit approves. The same field changed on any other
  component is an unrelated change and fails the edit. One exception: a
  step whose prompt is held in a file, before and after the turn, may have
  its `options.approved_prompt_artifact_hash` go from a value to null on any
  component. The server clears it whenever it reconciles that node, and a
  run binds the hash from the admitted snapshot. A change to another value,
  or on an inline-prompt step, still counts only on a named component.
  Required controls are planner-authored graph components. Name their node
  and edges in the edit expectation when the requested edit should add them.

The graph is compared by content, not by position where order carries no
meaning: nodes by id, outputs by name, edges by their endpoints, type and
label, and any list whose items all carry a distinct `id` (review rows, for
example) by that id. A description that is absent, null or empty text counts
as "no description"; the text `"null"` is a description.

The run ends with an `edit_battery_summary` line carrying
`"line": "longest run in a row: K of N"`, `complete`, `gold`, the first
failing edit, the skipped edits, `tool_calls_rejected_then_corrected`, the
count of server-written changes, `tool_coverage` (below), totals, the
server-time share, and how many edits ran with history shed and how many of
those passed. A complete attempt also reports `as_found_differences`: what
still differs from the graph the attempt started on (prompts are compared by
text, and server-written fields are ignored). Gold needs it to be empty. It
also reports `files_left_in_session`: each file in the session that was not
there when the attempt started, by id and filename, with `referenced` saying
whether the final graph still uses it. Prompt-file rounds leave such files
behind; `cleanup` can delete the unused ones. For the default and mixed
plans, an executed run exits 0 only on gold.

`tool_coverage` lists the editing tools used at least once against the 22
editing tools the Composer offers. The list is `EDITING_TOOLS` in the
battery, and a test pins it to the tool registry.

By default the first failing edit stops the attempt for good, and the attempt
never continues past it. `--keep-going` judges every edit instead, each
against the graph the previous edit actually left, for a full K-of-N
measurement. A failed structural edit usually makes later structural edits
fail too.

## Time and call figures

Each figure comes from what the web API already returns: the public
`llm_call_audit` rows and the assistant tool rows in the audit-grade messages
view. Nothing is estimated; a figure the rows do not carry is `null`.

| Field | Source |
| --- | --- |
| `wall_ms` | Client time from submitting the turn to the poll that saw it finish; resolution is the poll interval |
| `span_ms` | From the turn's first stored row to its last stored row or last provider-call finish |
| `provider_busy_ms` | Union of the turn's provider calls' `started_at`..`finished_at`; overlapping calls count once |
| `provider_latency_ms_sum` | Sum of the calls' `latency_ms` |
| `server_ms` | `span_ms - provider_busy_ms`: time in the turn with no provider call in flight. `null`, never negative, when the span is shorter than the provider time (a call that began before the turn's first stored row) |
| `provider_calls`, `budgeted_provider_calls` | Calls recorded for the turn, and those that carried a context-budget decision |
| `tool_calls_by_name`, `tool_outcomes` | Assistant tool calls by name, with the server-stamped outcome (`applied`, `rejected`, `failed`, `cancelled`, `completed`) |
| `tool_timings` | Each tool call with a timed invocation record on its tool row: tool name, status and `latency_ms` only |
| `tool_timings_complete`, `tool_busy_ms` | Whether every tool call had a timed record; if so, the union of their `started_at`..`finished_at`, else `null` |
| `server_ms_outside_provider_and_tools` | `span_ms` less the union of provider and tool intervals; `null` unless both are known |
| `calls` | Each provider call, sanitised: the usage, latency, finish-reason, model-label and cost fields, `request_byte_split` (message, tools and total bytes) and the numeric `context_budget` fields with the shed history indices and a count of stubbed tool results |
| `end_reviews` | Each END-phase advisor checkpoint record the view returned: `phase`, `verdict`, `publication_verdict`, `source` |

The summary gives `server_time_share_of_span` (server time over span),
`non_provider_share_of_wall`, the totals of `tool_busy_ms` and
`server_ms_outside_provider_and_tools` (`null` if any edit lacks them),
`edits_with_complete_tool_timings` and `end_reviews_recorded`.

The sanitising rule for `calls` is the reference rule: a text field is kept only
when it is a short token of letters, digits and `_ . / : -` that is not a
path or a URL; any other value drops the field. No prompt or reply text,
tool argument or result, hash, request id, call id or tool-call id is ever
written to the sanitised `calls` list. The checkpoint itself contains the
graph, edit messages, operation ids and file hashes.

Not available from the API, so not reported:

- queue wait before the worker started the turn: the operation status
  carries no admission or start timestamp;
- where server time went inside a turn (validation, persistence, advisor
  work): no per-phase timing is exposed;
- tool time on current servers: a primary tool row carries only a visible
  companion record with no timing, so `tool_timings_complete` is false and
  `tool_busy_ms` null; `server_ms` then still bounds all non-provider time;
- advisor end reviews on a server without the END review view: its
  messages view returns only provider-call and planner-attempt audit rows,
  so `end_reviews` is empty (see the structural-cycle workload below);
- advisor time versus planner time when their calls overlap.

## Structural-cycle workload

`--workload structural-cycle` sends the reference large-graph stress
workload instead of a plan file, and judges it with the reference verifier and
error codes. It repeats a ten-step cycle around an anchor step: add two passthrough
nodes before it and two after it, swap each pair, remove all four, and on the
tenth step restore the original route names. Cycle 1 names its nodes
`compact_*`, later cycles `cycle1_*`, `cycle2_*` and so on. The wording of
every step is the reference wording, pinned by a test; do not edit it.

A *position* is where a cycle edits: an upstream (a source or step), the
anchor step, and a downstream (a step or a sink). With `--fixture` the cycles
rotate through the positions in the fixture's manifest, so the edits land in
different places of the graph. Without it there is one position, the
reference one: `--source` → `--anchor` → `--sink` (defaults `source`,
`capacity_probe`, `results`). Giving both is refused.

```bash
python -m scripts.staging.composer_edit_battery plan --workload structural-cycle --steps 50 --fixture "$FIXTURE"
python -m scripts.staging.composer_edit_battery run --workload structural-cycle --steps 50 --fixture "$FIXTURE" \
  --base-url "$URL" --session "$SESSION" --account "$ACCOUNT" --state-dir "$STATE" --execute
```

For a downstream sink the wording says "the `<name>` sink", as the
reference wording does; a downstream step is just named. The `plan` action prints
the tenth step's restore values as `{was:/nodes/<anchor>/...}` fields; `run`
fills them from the graph as JSON text, as the reference runner does.

`--steps` is 1 to 60 (default 30). The step count and positions are part of
the attempt's identity: resuming with others is refused.

**The run changes the test graph.** Every step is a real, auto-committed
edit. Run it only on a session made for the run (see
[Large-graph fixture](#large-graph-fixture)), never on a graph anyone uses.
A complete cycle ends with the graph's original wiring; an attempt stopped
mid-cycle leaves passthrough nodes in place. `cleanup` does not apply to a
workload: set the fixture up again in a new session.

### What the battery checks before the first step

- each position's upstream routes straight into its anchor (a transform), and
  the anchor straight into its downstream, which is a sink exactly when the
  position says so;
- no node already has a name a cycle adds;
- the graph is valid, with its prompt and file reviews resolved, and the
  session is in auto-commit.

The summary reports the graph's counts as `baseline_graph_counts` (sources,
nodes, LLM nodes, sinks, prompt queries), and each step's result its
`graph_counts`.

### How a step is judged

Each step must pass all of these. The codes are the reference verifier's.

| Code | Fails when |
| --- | --- |
| `node_inventory_mismatch` | The node ids are not the starting graph's plus exactly the passthroughs the step should leave |
| `original_llm_content_changed` | A starting node changed beyond the wiring the step had to touch: the upstream's `on_success`, the anchor's `input` and `on_success`, a downstream step's `input`. The reference code name is kept; it covers every starting node, not only the LLM one |
| `source_content_changed` | A source changed (beyond the upstream source's `on_success`), or a source was added or removed |
| `sink_content_changed` | Any output changed |
| `metadata_changed` | The graph metadata changed |
| `routing_mismatch` | The chain from the upstream does not visit the step's nodes in order |
| `unexpected_auxiliary_plugin` | A node other than the anchor in the chain is not a passthrough transform |
| `routing_does_not_reach_sink` | The chain does not end at the downstream (the sink, or the downstream step's `input`) |
| `baseline_routing_not_restored` | At the end of a cycle, the original route names around the anchor are not back |
| `runtime_validation_failed` | The graph is not valid |
| `operation_not_completed` | The turn did not complete |
| `operation_result_unavailable` | The completed turn has no result |
| `publication_rejected` | The reply was rejected at publication |
| `no_published_reply` | The reply has no non-blank text |
| `additional_system_notice_requires_review` | The reply carries a trusted system notice other than the checkpoint save status |
| `end_review_not_clean_and_admitted` | The turn's last end review is not verdict `clean` with publication verdict `ADMIT` |

The battery also keeps two of its own findings: `evidence_not_settled_*`
(the turn's audit rows never settled) and `no_successful_provider_call`. The
second holds the rule that the LLM does the job: a step the provider took no
part in is never a pass. Plan expectations, unrelated-change and tool-call
findings do not apply to the workload; the verifier's state check covers the
whole graph instead.

Plan-file edits never required an end review. They required a completed
turn, a successful provider call, settled evidence, the plan's expectations,
no unrelated change, no new validation error and the specified tool checks.

The reference runner read each turn's end review from the database. A
server with the END review view returns it through the audit-grade messages
view: under `include_llm_audit=true` each END-phase
`advisor_checkpoint_pass_audit` row comes back as a `role="audit"` row with
the fields `phase`, `pass_index`, `verdict`, `source`, `provider_attempts`
and `publication_verdict`, and the response carries the header
`X-Elspeth-End-Review-Rows-Omitted`: the count of stored END rows left out
because they did not parse. An older server returns no END rows and no
header; there no route carries the verdict, and
`composer_meta.completion_gates` on the state shows a blocking advisor gate,
never a pass, so it cannot tell a clean review from none.

`--end-review-evidence`:

| Mode | A recorded review that is not clean and admitted | A step with no recorded review |
| --- | --- | --- |
| `required` (the reference rule) | fails the step | fails the step |
| `if-recorded` | fails the step | warning `end_review_not_recorded` |
| `auto` (default) | fails the step | `required` when the messages view sets the header, `if-recorded` when it does not |

`auto` decides from the response, never from a version string. Each step's
result records what the battery saw as `end_review_view`
(`exposed`, `rows_omitted`). The summary's `end_reviews.line` says in words
how many steps were verified; on a server without the view and with no
review seen it reads "end reviews: none exposed by this server; not
verified", and `end_reviews.verified` is false. A server that left rows out
adds "the server left out N end review rows it could not read". Report which
mode a run used, and quote the line.

The first failing step stops the attempt; `--keep-going` judges every step.
A workload run exits 0 when every requested step passed. The summary still
reports `gold` (50 or more steps, all passed, fixture as found).

## Large-graph fixture

`scripts/staging/large_graph_fixture.py` writes a synthetic large graph for
the workload, and the battery's `setup` action creates it in a session. All
names, fields and text are made up from a seed; the same seed and arguments
give the same bytes.

The `acceptance` preset is wired like a multi-step assessment graph rather than one
big LLM block: a CSV source with a fixed schema of 14 fields, bound to an
uploaded file, with validation failures routed to the error sink; a
`file_inject` step with file-held content; two case-study chains (an
assessment LLM step feeding a multi-query scoring step); evidence checks, a
cross-case comparison, risk and equity reviews and a larger multi-query
overall rubric; a gate that routes low scores to a moderation-queue sink;
summary and feedback LLM steps; truncate steps capping case text before the
steps that read it; and a final `field_mapper` into a main sink that
declares its fields. Every LLM step declares `required_input_fields` that
earlier steps produce, and its prompts name those fields. All prompt text is
file-held: single-prompt steps hold a system and a user prompt in files;
multi-query steps hold their rubric (system prompt) and every query template
in files, each template bound to its designed slot
`node:<step>.options.queries.<query>.template` and left out of the YAML.

| Default (acceptance) | Value |
| --- | --- |
| Steps (transforms and gates) | 27 |
| LLM steps | 12 (4 multi-query: 3, 3, 3 and 8 queries) |
| Prompt files | 39, holding exactly 200,000 bytes: 16 single-step prompts (1.7-2.4 KB), 17 query templates (4.5-6.5 KB), 4 rubrics (11-18 KB), 2 injected files (7-13 KB) |
| Sinks | 3 (main, error, moderation queue) |
| Graph document once imported | about 38 KB: the prompt text stays in the bound files |
| Positions | after the source, mid-chain between two LLM steps, at the final mapper |

`--steps`, `--llm-steps`, `--queries-per-llm-step` (the 3 scoring steps),
`--large-queries` (the overall rubric), `--total-prompt-bytes`,
`--inject-files` and `--seed` change the size; the counts and bytes are met
exactly. `--query-templates inline` writes the query templates into the
YAML instead (short ones, for comparison); `--file-inject omit` leaves the
`file_inject` step out. `--profile` names the LLM profile the steps use on
the target server (default `task-role`). The generator refuses a prompt file
over the server's per-file cap (256 KiB, read from `core/blobs_inline.py`).

The `single-node` preset reproduces a large single-step shape for a
like-for-like comparison with earlier measurements: source `source`, one LLM node
`capacity_probe` with 32 file-held query templates of 15,600 bytes
(499,200 bytes), a 4,000-byte system prompt file, and sinks `results` and
`errors`. `--queries-per-llm-step` and `--total-prompt-bytes` change the
count and the size (the system prompt stays 4,000 bytes; the rest is split
evenly over the queries). With `--query-templates inline` the templates are
written into the YAML as literal blocks: 518,741 characters, 5,547 under the
YAML import limit of 524,288.

### Limits a large graph meets (measured during 0.8.16 development)

**Aggregate file-held text: 4 MiB.** The text bound to a graph's files may
total at most 4,194,304 bytes (`BLOB_INLINE_AGGREGATE_BYTE_CAP`). Each file
at a template position must also stay under the template limit (64 KiB), so
a graph near the total needs many files. Measured through the real import
(`tests/unit/scripts/staging/test_large_graph_fixture.py`):

| Fixture | Files | Bytes | Result |
| --- | --- | --- | --- |
| `--preset single-node --queries-per-llm-step 100 --total-prompt-bytes 3774873` (0.9 × cap) | 101 | 3,774,873 | imports, valid |
| `--preset single-node --queries-per-llm-step 100 --total-prompt-bytes 4294304` (cap + 100,000) | 101 | 4,294,304 | HTTP 413 `prompt_file_too_large` at import |

Over the cap the import is refused with the figures and "Nothing was
imported"; no graph is saved.

**State scan: 4,096 values.** The credential scan stops at 4,096 values
(`CredentialTraversalPolicy.max_nodes`). Reaching that limit does not
refuse the import. The manifest's
`state_scan_values_at_import` is that count for the graph as the YAML
alone reads, measured with the server's own importer and scan. Each file-held
template's marker adds values once bound, and the import scans the state with
the markers bound:

| Fixture (single-node) | Values in the YAML | Values bound | Result |
| --- | --- | --- | --- |
| 251 file-held queries | 3,080 | 4,092 | imports, valid, readable |
| 252 file-held queries | 3,092 | 4,108 | imports, valid, readable |
| 309 inline queries (400 B) | 4,085 | 4,094 | imports, valid |
| 310 inline queries (400 B) | 4,098 | - | imports, valid, readable |

In this generator's query shape a file-held query adds 16 stored values and
an inline one 13.

### `file_inject` content

The default `--file-inject file` holds the `file_inject` content in uploaded
files. It validates on servers with the `file_inject` producer-guarantee fix
(0.8.16 onward); on older servers authoring validation reports
"Producer guarantees: (none)" for every later step. `--file-inject omit`
leaves the step out for those servers. The composer refuses `file_inject`
content written into the YAML, so there is no inline form.

### Creating the session

```bash
python -m scripts.staging.large_graph_fixture --preset acceptance --out "$FIXTURE"
python -m scripts.staging.composer_edit_battery setup --fixture "$FIXTURE" \
  --base-url "$URL" --session "$NEW_SESSION" --account "$ACCOUNT" --execute
```

`--out` must be an empty directory outside the repository. Create a new,
empty session in the Composer first. Without `--execute`, `setup` prints
what it would upload and contacts nothing. With `--execute`, it does the following.

1. It refuses a session that already has a graph.
2. It uploads the source data and prompt files, then imports `pipeline.yaml` with
   their bindings through `POST /state/yaml`.
3. It accepts each prompt review only after checking that it belongs to one of
   the fixture's LLM steps and shows exactly the text uploaded for that step.
4. For LLM steps listed in the fixture manifest, setup accepts the decision
   to proceed without a prompt shield. It logs each acceptance as
   `fixture_risk_accepted` and lists the steps in `risk_cards_accepted`.
5. It leaves every other non-prompt review for you. Setup fails if any review
   remains pending or the graph is invalid.

The fixture directory's `manifest.json` lists every file with its digest, the
positions and the measured sizes; the battery refuses a fixture whose files
no longer match it.

## Run it against a local server

Start a local server as in
[Run the Web Composer locally](../guides/web-local-development.md), sign in,
and import or build the large graph in a session. Find the session id with
`GET /api/sessions` or from the session's address in the browser. Then:

```bash
export ELSPETH_BATTERY_PASSWORD='<password>'   # or use --token-env with a bearer token
python -m scripts.staging.composer_edit_battery run \
  --base-url http://127.0.0.1:8451 \
  --session <session-id> \
  --account <username> --password-env ELSPETH_BATTERY_PASSWORD \
  --state-dir <state-dir>
```

That is the dry run: it validates the plan and prints what it would do,
without contacting the server. Add `--execute` to send the edits. Plain
`http` is accepted only for a loopback host. Every deployment value is a flag
or an environment variable (`ELSPETH_OPS_BASE_URL`, `ELSPETH_OPS_SESSION`,
`ELSPETH_OPS_ACCOUNT`, `ELSPETH_OPS_STATE_DIR`); a missing one is a usage
error, never a default. `<state-dir>` must be outside the repository: the
receipts hold graphs and prompt text.

Other actions:

```bash
python -m scripts.staging.composer_edit_battery plan [--plan <file>]
python -m scripts.staging.composer_edit_battery report --session <session-id> --state-dir <state-dir> [--attempt <n>]
```

`plan` lists the edits and their roles, with the plan's tool coverage.
`report` prints the saved verdicts and summary of an
attempt without contacting the server.

### Leftovers and cleanup

```bash
python -m scripts.staging.composer_edit_battery cleanup \
  --base-url http://127.0.0.1:8451 --session <session-id> \
  --account <username> --password-env ELSPETH_BATTERY_PASSWORD --state-dir <state-dir> \
  --attempt <attempt> [--plan <plan>] [--execute]
```

Without `--execute`, `cleanup` makes no network call at all: it prints what
it would do (from the saved attempt in `<state-dir>`, if there is one) and
exits 0. Pass the `--attempt` and `--plan` the attempt ran with so it finds
that attempt.

With `--execute` it asks the Composer, one ordinary chat turn at a time, to
remove what a battery attempt left, in this order: `battery_*` sources
together with the `battery_*` steps and outputs that only they feed (one turn,
because a step without its source is a graph error), the other `battery_*`
outputs, the other `battery_*` steps (reconnecting what fed each one to what it fed), battery
marker sentences in prompts, the pipeline name, then files the graph no
longer uses. Every cleanup turn is judged like a battery edit: it must
complete with a successful provider call, make exactly the removal asked for,
change nothing else, add no validation error and use an acceptable tool. A
marker removal opens a prompt review card; cleanup approves it only on a
clean verdict and only when the card shows the node's current prompt, as a
battery edit does. The first turn whose verdict is not clean stops the
cleanup.

Two things need the saved attempt (same `--state-dir`, `--attempt`, `--plan`
and session). The pipeline name is put back to the name in the attempt's
starting graph; without the attempt, a battery pipeline name is only reported.
Files are deleted when they were added since the attempt started and no step
uses them; without the attempt, only unused files named `battery_*` are.

Cleanup ends with a `cleanup_result` line: the number of turns, the failed
turn (if any), the leftovers still on the graph, files still left, and any
review card that is still pending and was not there before the cleanup
began. It exits 0 only when the cleanup turns all passed and all of those
lists are empty. Check the cleanup turns in the Composer before starting a new
attempt.

## Fitting the plan to the graph

The plans name these roles, resolved when an attempt starts:

| Role | Resolved to | Required |
| --- | --- | --- |
| `source` | The first source | yes |
| `head` | The single node fed by that source | yes |
| `llm_file` | The first transform whose `prompt_template` is bound to a prompt file | yes |
| `llm_inline` | The first transform whose `prompt_template` is inline text | mixed plan only |
| `output` | The first output | yes |
| `csv_source` | A `csv` source with no explicit `skip_rows` option | optional |
| `secret_node`, `secret_option`, `secret_name` | The first node with an option holding a secret reference, that option, and the secret it names | optional, mixed plan only |
| `spare_secret` | A second secret the operator names with `--target spare_secret=NAME` | optional, mixed plan only |
| `first_secret`, `second_secret` | Two server secrets the operator names with `--target`, for the database output's address | optional, default plan only |

When a graph has no component for a required role, the battery stops before
sending anything and names the role. Name a component with
`--target ROLE=ID`, or use a plan that fits the graph. An edit whose optional
role is absent is skipped as not applicable: it is reported in
`skipped_not_applicable`, is not judged, and neither extends nor breaks the
run in a row. The roles and resolved messages are saved with the attempt, and
a resumed attempt reuses them.

An edit whose every expectation sets `max_tokens` or `temperature` on a step
that binds an operator `profile` (or restores one there) is also not
applicable: the profile owns those options and the server refuses them on
such a step (`plugin_options_invalid`). It is skipped the same way, with
`profile_owned` naming the pointers. Only the mixed plan has such edits.

Count rule: gold needs at least 50 applicable edits, and each shipped plan keeps
at least 52 applicable on the acceptance shape (every LLM step profile-bound, a
csv source, no secret reference); `test_shipped_edit_plans.py` enforces it.

The edits of both plans cover, with each edit's acceptable tools:
- pipeline name and description (`set_metadata`);
- inserting, describing, reordering, renaming and removing temporary
  passthrough steps between the source and its head (`splice_transform`,
  `upsert_node`, `remove_node`). A new step is checked field by field:
  plugin, node type, error routing, only the expected option keys, and every
  other field unset except a description (allowed on the step the edit
  creates, and reported). A rename must keep every field but the id and routing;
- temporary outputs, their path and description, and error routing to them
  and away again (`set_output`, `patch_output_options`, `upsert_edge`,
  `remove_edge`, `remove_output`). Edge changes are allowed only on edges
  touching the named components;
- an LLM step's description and its restoration (`upsert_node`), and in the
  mixed plan LLM option patches (`patch_node_options`);
- a new prompt file holding the step's prompt with a sentence added, which
  must use both `create_blob` and `wire_blob_inline_ref`, then small changes
  to that file-held prompt (`wire_blob_inline_ref`; the Composer cannot change
  a bound file's bytes, so it writes a new file and re-points the step, and
  the verdict records the tools it used);
- in the mixed plan, inline prompt sentence edits (`change_substring`,
  `patch_node_options`);
- optional: a source option set and removed (`patch_source_options`,
  `set_source`), and in the mixed plan a secret reference switched to the spare
  secret and back (`wire_secret_ref`);
- in the default plan, the side branch described under
  [What the default plan covers](#what-the-default-plan-covers);
- restoring each changed name and description.

No edit message names a tool. Run `plan` to see each plan's tool-coverage
table.

### Plan format

A plan is JSON with `format` `elspeth-composer-edit-plan/2`, a `name`,
`forbidden_tools`, `targets` (role name to resolver; `"optional": true` makes
a role optional) and `edits`. Each edit has:
- an `id`;
- the chat `message`, which must not name a tool;
- `expect`, a list of expectations;
- `tools_any` (at least one must be used) and/or `tools_all` (every one must
  be used);
- optionally `may_change` (specific pointer prefixes allowed to change, never
  a whole collection), `edges_touching` (components whose edges may change)
  and `approve` (below).

Pointers are JSON pointers into the graph view: `sources`, `nodes` keyed by
id, `outputs` keyed by name, `metadata` and `edges` keyed by content.
`{role}` fills in a resolved role. `{was:/pointer}` fills in the value at the
start of the attempt. The expectation forms are listed in the docstring of
`scripts/staging/edit_plan.py`:
- `equals`, `ends_with`, `present`, `absent`, `unchanged`;
- `restored`;
- `chain`;
- `text` with `append`, `replace` or `remove`;
- `new_node`, `new_output`, `new_source` and `renamed_node`;
- `bound`, `bound_files` and `files` for the files the graph points at;
- `session_file` and `no_session_file` for a file by its name, whether or not
  the graph uses it.

## File-binding plan

`scripts/staging/edit_plans/composer_file_bindings.json` tests connecting a
step or source to a file and re-pointing it at another file, from an empty
pipeline. It has 35 edits, all applicable on any server (it names no graph
role), and needs no fixture: the files it uses are tiny invented samples in
`scripts/staging/edit_plans/files/`.

In order: a csv source and a json output (the source then re-pointed at three
other files, and the output at another file name); a reference join, its
reference file re-pointed three times; an LLM step with an inline prompt, its
prompt then bound to three uploaded files in turn and its system prompt bound
to three more, then each re-bound to a file the Composer is asked to write; a
multi-query LLM step whose query template is bound and re-bound twice; a
`file_inject` step whose file entry is bound and re-bound twice; a reference
join with a named table, bound and re-bound twice; every step removed; the
source replaced by a one-row-per-file source over two files, then re-pointed
at two others; and finally the source and output removed.

What it adds to the battery (the default plan also uses `attach`, `bound` and
`card`):

- It needs a new, empty session (`"start": "empty"`). A session with no graph
  reads as the empty pipeline. It refuses a session that already holds a file
  with one of the plan's file names.
- Before an edit's message, the battery uploads that edit's files (`attach`)
  through `POST .../blobs`, as the user would, and saves each file id before
  sending the message. A resumed run reuses a recorded upload, or an upload of
  the same name and content it made but had not recorded. The Composer does
  the wiring; the battery never binds a file.
- `bound` checks which file a binding points at: the source's file, or a
  file marker in a step's option (`reference_content`,
  `tables/<name>/reference_content`, `prompt_template`, `system_prompt`,
  `queries/<name>/template`, `files/<name>/content`). It must be the file the
  battery uploaded under that name, or, for a file the Composer was asked to
  write, a file of that name written by the assistant holding exactly the
  asked text. `files` checks the whole graph: the names of the files it points
  at, once per binding, are exactly those listed. Together they show the new
  file is bound and the previous one no longer is.
- An `approve` with a `card` requires the prompt review card and checks its
  kind: `user_files` when every prompt slot of the step is bound to a file
  the user uploaded (the light card), `agent_written` otherwise (inline text,
  or a file the Composer wrote). A card of the other kind is a finding and is
  not approved; no card is a finding.
- The last edit lists `new_errors` (`no_source_configured`,
  `no_sinks_configured`): an empty pipeline carries them, and no other new
  error is allowed.
- It passes on its own rule (`"pass_rule": "all_passed_as_found"`): every
  edit passed in one attempt and the pipeline left empty, as found. It is never
  gold, which is the 50-edit measure; the summary reports both.

The server's plugin allowlist must allow `source:csv`, `source:blob_rows`,
`transform:reference_join`, `transform:llm`, `transform:file_inject` and
`sink:json`.

```bash
python -m scripts.staging.composer_edit_battery plan --plan scripts/staging/edit_plans/composer_file_bindings.json
python -m scripts.staging.composer_edit_battery run --plan scripts/staging/edit_plans/composer_file_bindings.json \
  --base-url "$URL" --session "$NEW_EMPTY_SESSION" --account "$ACCOUNT" --state-dir "$STATE" --execute
```

## Prompt-wording plan

`scripts/staging/edit_plans/composer_prompt_edits_50.json` measures a
common workflow: changing the wording of a prompt held in a file by
asking in chat. It is written for one fixture, `fx-acc30`, the acceptance
preset with 30 steps, 14 LLM steps, 17 queries and 43 prompt files the user
uploaded:

```bash
python -m scripts.staging.large_graph_fixture --preset acceptance --steps 30 --llm-steps 14 \
  --total-prompt-bytes 300000 --out "$FIXTURE"
python -m scripts.staging.composer_edit_battery setup --fixture "$FIXTURE" \
  --base-url "$URL" --session "$NEW_SESSION" --account "$ACCOUNT" --execute
python -m scripts.staging.composer_edit_battery plan --plan scripts/staging/edit_plans/composer_prompt_edits_50.json
python -m scripts.staging.composer_edit_battery run --plan scripts/staging/edit_plans/composer_prompt_edits_50.json \
  --base-url "$URL" --session "$NEW_SESSION" --account "$ACCOUNT" --state-dir "$STATE" --execute
```

It has 54 edits, all applicable on that fixture, and is judged by the gold
rule. Each of its 14 roles is one LLM step named by id (`named_llm_step`): the
step must exist and hold a prompt in a file. The battery checks those roles
before sending anything. Each edit adds a marker sentence directly after
a named sentence of the file, changes that marker or removes it again, in 26
of the fixture's 41 prompt slots across all 14 steps: system prompts (three of
them rubrics of about 21 KB), prompts and query templates. It also asks for two prompts
to be moved into new files the Composer writes and then edited, changes two
steps in one message (twice), edits one 21 KB system prompt five times in a row,
and sends three no-op requests. Every marker is removed again, so the graph is
left as found.

What it judges, beyond the usual verdict:

- Byte for byte. Every wording change is a `text` `replace` with
  `"exact": true`: the bytes the server returns for the file the step uses
  afterwards must be the old file's bytes with that one replacement, and the
  bytes its marker's `sha256` pins. Nothing is stripped or normalised, so a
  final newline added or dropped, LF turned into CRLF, or `é` stored as `e`
  plus a combining accent all fail it, as does any other changed byte. The
  finding names the first differing byte:
  `expect[0]:text:PTR:first_difference_at_byte_N_expected_E_bytes_got_G`.
  Before sending, the old sentence must occur exactly once in the file
  (`precondition:expect[0]_anchor_count_N` otherwise). Without `exact`, a
  `replace` compares the decoded text, and `append`, `remove` and `bound`
  `content` ignore trailing whitespace; other plans keep that behaviour. The
  Composer cannot rewrite a bound file (`update_blob` refuses it with
  `blob_bound_update`). `change_substring` accepts only inline prompt targets.
  To change a bound prompt file, the Composer writes a new file and re-points the
  slot: each wording edit needs `wire_blob_inline_ref` and one of
  `create_blob` or `update_blob`.
- The slot and the rest of the step stay as they were: a change to another
  slot or option, or to another step, is an unrelated change.
- The card. Every wording edit names an `agent_written` card for each step it
  changes (the new file is one the Composer wrote), marked `blocks_run`: the
  step's `interpretation_review_pending` error must be on the graph before the
  battery approves the card, or the edit fails with
  `review_did_not_block_run:` and nothing is approved. A message that changes
  two steps lists two cards; each must open and be approved.
- A no-op (`unchanged`): the step's file already holds the asked-for
  sentence, and that is checked before the message is sent. The edit passes
  only if the graph is unchanged (the same file binding, with the bytes its
  marker pins), no card opens, and every session file is as it was, by id
  and content hash (`no_op_file_added:` and the like otherwise). It names no
  tools.
- Recorded per edit, not only as findings: `completion_tokens` (the sum over
  the edit's provider calls, `null` if a call lacks a count; split by the
  model each call requested in `evidence.completion_tokens_by_model`), and
  `text_checks`, one record per prompt it changes or asks to leave alone,
  with `bytes_before`, `bytes_after`, `byte_exact` and `first_difference_at`,
  plus `byte_exact` for the edit as a whole. The summary totals the tokens
  and gives `byte_exact: {edits_checked, exact, not_exact}`.
- The model is not part of the plan. The server's `ELSPETH_WEB__COMPOSER_MODEL`
  (and `ELSPETH_WEB__COMPOSER_ADVISOR_MODEL` for the advisor) picks it, read
  once at startup; run the same plan on each model by restarting the server
  with another value.

The fixture has no accepted vague term: every prompt is held in a file, and a
vague term lives only in a structured inline prompt (`prompt_template_parts`),
so the plan has no edit that checks an accepted term is kept.
`test_prompt_edit_plan.py` rebuilds the fixture from its spec, checks it is
`fx-acc30` by digest, and runs the plan to gold against a simulated Composer.

## Prompt review cards

A prompt change opens a review card that the user must approve before the
graph validates. An edit with `"approve": {"kind": "llm_prompt_template",
"node": "{role}"}` lets the battery act as that user. It does so only on a
turn whose verdict is otherwise clean (expectations hold, nothing unexpected
changed, no new validation error, no tool finding), only for a card on the
named node, and only when the card shows exactly the node's current prompt
text and files. It then resolves the card `accepted_as_drafted` through
`POST .../interpretations/{id}/resolve`. The resolve writes the node's
`approved_prompt_artifact_hash` and settles its requirement row; those are
server-written. Any other change the approval makes fails the edit
(`approval_changed:`). The one validation error judged after the approval
rather than before it is the `interpretation_review_pending` error for exactly
the node and kind the edit approves, since the card the edit opens is the one
it then approves. After the approval, every validation error that was not there
before the turn fails the edit (`after_approval:new_validation_error:`), so a
card the approval does not clear still fails it. A pending review on any other
node fails the edit before any approval. This exercises approval authority on
the signed-in account: run the battery only on a session made for testing.

## Safety properties and resuming

- Every edit is an ordinary chat message; the battery never writes graph
  state.
- It refuses a session in `explicit_approve` trust mode, and a new attempt on
  a graph holding leftovers.
- Each edit's operation id is saved before it is submitted. A resumed run
  polls a recorded submission. If submission was not recorded, it sends the
  edit with the saved operation id.
- An attempt resumes only from a checkpoint for the same session, attempt and
  plan (SHA-256 includes the plan's attachments).
- Before each new edit, the live graph must equal the graph the previous edit
  left. A change made outside the battery stops the attempt.
- A stopped attempt never continues. Inspect the checkpoint and the receipts
  for submitted edits (`edit-battery-<attempt>-<session>-edit-<n>.json` in `<state-dir>`), then
  start a new `--attempt`.

The battery tests are in `tests/unit/scripts/staging/`.

Load on the server: per submitted edit the battery makes two state reads (before
and after, plus one after an approval) and one turn submission. It polls once
immediately, then waits the longer of `--poll-seconds` (default 2) and the
saved `poll_after_ms` between polls. It makes two to six checks of the message
rows. Each check can read several pages and starts again at offset zero if
the new rows omit the operation. Those reads use the audit-grade messages
view, which records an access entry each time. The battery reads the trust
mode at each start or resume.
