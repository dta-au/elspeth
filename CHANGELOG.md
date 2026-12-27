# Changelog

All notable changes to ELSPETH are documented here. The current release is
recorded in full. Older entries are summarised: each keeps what the release
was and what an upgrader still needs (upgrade actions, breaking changes,
schema-epoch cutovers, required or renamed settings and removed features).
The full history is in the repository's releases and commit history.

---

## 0.8.21 - 2026-12-17

The Web Composer no longer adds a required prompt-shield or content-safety
control for you: an edit that would leave an LLM step without a control the
deployment requires is refused and changes nothing. In an admitted Sessions
store, Composer conversations with tool calls recorded by an earlier release
cannot show their transcript or continue in this release; the pipeline, its
YAML export and its runs stay readable. Composer reads saved graphs only in the
current snapshot format, and this release does not migrate stored graphs.
Payload purge requires explicit enrollment. The session epoch moves to 85
and the Landscape epoch moves to 56. Preserve both old stores with the
application that recorded them and provision new stores. Earlier releases
refuse stores created by 0.8.21. Resuming a run
across a release is not supported; finish or abandon interrupted runs before
upgrading. The dated entry does not establish qualification, a published tag
or an image.

### Upgrade notes

- **Expect exit code 1 or 2 from a file that cannot be read to its end.** Scripts that took exit code 0 for such a run
  now see the failure, and a pipeline that names the run in `depends_on` does not start any more. A daily file that always
  had one bad quote fails like this for the first time after the upgrade. Correct the file at the place that the closing
  line names and start a new run. A custom source that cannot read the rest of its input raises `SourceNotReadToEndError`; see the
  [plugin protocol](docs/contracts/plugin-protocol.md).
- Make a one-time check of CSV files you appended to. Without a final line ending, the first appended row could have joined the last record.
- **Add `on_error` to every gate.** ELSPETH refuses a pipeline without it
  before anything runs. Search for `^gates:` across settings files, then run
  `elspeth validate --settings <file>` to name each gate missing the field.
  Name a sink to keep the row's original values, or choose `discard` to
  send it to no output. The audit trail keeps the outcome and reason.

  ```yaml
  gates:
    - name: amount_threshold
      input: gate_in
      condition: "row['amount'] > 1000"
      routes: {"true": high_values, "false": output}
      on_error: gate_errors  # Added here. Define gate_errors under sinks.
  ```

  Web import refuses a YAML file with a missing gate choice. The message
  names `gates.item.on_error` and gives both choices.
- **Names that differ only in capitals are refused.** Two sources `Orders` and `orders`, two outputs, two queues or two
  settings that a run reads as one name stop the file or pipeline before it starts, and so do two such names in
  `ELSPETH_*` variables. The message names both; rename or remove one. Earlier releases kept only the later of the two
  without a message, and a file with two such queues ran. Check earlier runs of such a pipeline: rows of one source may
  be missing, or rows may be in the other output's file.
- **The YAML import refuses a pipeline that could not be opened afterwards.** Source, output and queue names, also those
  from an older export, must be in lower case, in the form the message shows. The present draft stays. Correct the file
  and import it again. Shared pipelines and library entries follow the same rule.
- **Only the settings file you name is read.** A `<name>.local.yaml` and a `dynaconf_hooks.py` beside it were used without
  a message, and so were `DYNACONF_*` variables. A file named in a `*_FOR_DYNACONF` variable was merged or took its
  place. Move such values into the settings file or into `ELSPETH_*` variables. A marker that names a setting of the
  library itself, such as `@jinja {{ this.current_env }}`, is no longer filled in.
- **On PostgreSQL, the audit database sessions of a run have a name of their own.** It is
  `elspeth:<run id>:<process>`, for example `elspeth:4f0c…:9ab31c07`, and replaces an
  `application_name` in the database URL while the run uses the session. Change a filter or
  an alert that looks for your own name. See
  [Database URLs](docs/reference/configuration.md#database-urls).
- **A command no longer fails because a telemetry exporter failed with an error
  of its own.** `elspeth run` could end with that error after a complete run. It
  now ends with the run's own result. If you noticed broken telemetry by the exit
  code, watch the log instead: "A telemetry exporter failed with an error of its
  own", and at the end `events_dropped` with the number of lost events. Failed
  connections are not affected: `fail_on_total_exporter_failure` keeps its
  meaning. See [Telemetry](docs/guides/telemetry.md#an-exporter-failed-with-an-error-of-its-own).
- **A run started from the Web may give other values than before, namely the
  ones its pipeline declares.** A Web run now follows the declared order of
  branches and sources, as the command line does. Before, they were sorted by
  name, as a program sorts text (`b10` before `b2`, capitals first). Nothing
  changes if your names are declared in that order. Look at earlier runs of
  these pipelines, and start them again if you need the declared result:
  - a coalesce with `merge: union` where several branches write the same field
    and `union_collision_policy` is `last_wins` (the default) or `first_wins`.
    The last (or first) branch by name won, and now the declared one wins. In
    the audit database of the run, `node_states.context_after_json` holds the
    order that a merge used in `union_field_collisions`, and the branch that won
    in `union_field_origins`. Compare the order with the pipeline. A field is
    listed also when all branches wrote the same value;
  - several sources, if the order of their rows matters. The sources were read
    in that sorted order. `nodes.sequence_in_pipeline` holds the order that a
    run used.

  This release does not open the audit database of an earlier one. Read it with
  the release that wrote it, or with SQL.
- **Share a pipeline again if its branches or sources are not declared in
  sorted order.** A shared review and a copy imported from it now keep the
  declared order. A copy that was imported before has them sorted by name.
  Import it again from a new link, or put its branches and sources in order.
- **If a Composer MCP session file of an earlier release loads, check its
  order.** It has its sources, branches and routes sorted by name and is read in
  the order it has. Put them in order after loading it. The same can hold for a
  long pipeline that the model read in parts and then submitted again.
- **Start `elspeth` from the folder that holds your `.env`, or name the file
  with `--env-file`.** The command line loads the `.env` of the folder it is
  started in and searches no other folder. If your `.env` is in a folder
  further up, start from there, or run
  `elspeth --env-file /path/to/.env run ...`. A script or service that starts
  in a subfolder needs the option too. A line on stderr gives the path of the
  file that was loaded, and `--no-dotenv` loads none. LiteLLM's own `.env`
  search is off, unless you export `LITELLM_MODE=DEV`. The MCP servers, and a
  web server that you start with `uvicorn`, therefore load no `.env`: export
  the variables they need.
- **Keep chat messages within 10,000 characters.** Longer ones are refused.
- **Finish or cancel running runs before you change the allowed plugins, their
  credentials or the rate limits.** A run that is interrupted across such a
  change ends, also when it does not use the changed plugin or credential. Run
  it again. A credential that is only missing ends no run: the run waits and
  continues once the credential is back, or until its user cancels it.
- **Where the prompt shield is required, send every source that feeds a queue before an LLM step through it,** or put
  one shield behind the queue. The run is refused otherwise. The message names up to three pairs of queue and source.
- **Names of sources, queues and outputs, and the labels and destinations of gate routes, may not end with a line
  break.** Such a settings file is refused.
- **Where content safety is required, every output that the answers of an LLM step reach needs it.** The run is
  refused otherwise.
- **`keyword_filter` with `fields: all` also scans inside objects and lists, including the keys inside them.** The names
  of the fields themselves are not searched. Name the fields if you want to scan only some.
- **ELSPETH refuses every text over 10,000 characters in `azure_content_safety` and `azure_prompt_shield` before any
  call.** This includes plain texts and fields you name, and the row goes to its error route.
- **With `fields: all`, these two also send the text inside objects and lists to Azure, including the keys.** Each such
  field is one text and one call per row. A finding there, or more than 10,000 characters, fails the row.
- **Give each output its own path.** Settings in which two outputs write to one
  file or object are refused before the run starts. Local outputs may share a
  path if each uses `append_or_create` or `auto_increment`; appending needs one
  format. The audit export always needs its own path. The message names the
  outputs, the path and the choices.
- **End a running web run before you take it over from the command line.** A
  web server now continues a run that a web server started, for as long as the
  run is recorded as `running`. `elspeth resume <run_id> --execute` refuses it
  with the reason `run_owned_by_admitting_service` and writes nothing. To take
  the run over, first end it with `elspeth abandon <run_id> --execute`. A web
  run that has failed or is interrupted can be resumed from the command line
  as before. Change scripts that resume a web run after its server was killed.
- **A stored pipeline draft may hold one more metadata key.** `owed_decisions`
  is there only when a step with a decision was removed. Tools that read the
  Sessions store directly must allow it; the API and the YAML export leave it out.
- **Check the settings of the Landscape PostgreSQL server.** A run now
  starts only if the server stores each commit durably. PostgreSQL needs
  `fsync` and `full_page_writes` on, any `synchronous_commit` level except
  `off`, and a connection to the primary. Aurora PostgreSQL needs
  `synchronous_commit=on` and a connection to the writer. A refusal names the
  setting and its value. The web deployment doctor reports the same check as
  `landscape_commit_route`; update automation that expects an exact list of
  checks. A commit is durable on the primary only: after a failover to a
  standby, synchronous or not, recent commits can be missing. On PostgreSQL,
  payload purge and `reconcile-payloads --delete` are refused while
  `synchronous_standby_names` is set. Finish a pending purge before you set
  the names: a run that writes content which it reserved waits for the purge,
  and ends as failed when nothing finishes it. See
  [Commit requirements](docs/runbooks/database-maintenance.md#commit-requirements).
- **Send the times of `PATCH /api/composer-preferences` with a zone.**
  `freeform_intro_dismissed_at` and `tutorial_completed_at` need `Z` or an
  offset. A time without one receives HTTP 422.
- **Expect the Composer MCP server to keep running past a damaged session.**
  The server used to refuse every call after one session's stored data
  proved damaged. It now refuses that session alone, with the code
  `session_damaged` and a message that names it. Other sessions keep
  working. Unsaved work that proves damaged is refused in the same way, with
  a null `session_id`. So is a session whose event file refuses a record. The
  server then keeps that session's records in
  `<session_id>.events.recovered.jsonl`. Alert on the code if you relied on
  the server stopping. Damage that the server cannot tie to one session, or
  cannot record, still stops it. See the [lifecycle guide](docs/guides/composer-mcp-lifecycle.md#tool-call-records).
- **Send the sign-in cookies with `POST /api/auth/sso/complete`.** A single
  sign-on sign-in completes in the browser that started it, and an API
  client completes it from that browser session,
  [with its cookies](docs/reference/remote-desktop-api/0.8.21.md#complete-single-sign-on-in-the-browser-that-started-it).
- **Sign in after verifying an email address.** With
  `registration_mode: email_verified`, `POST /api/auth/verify-email` answers
  [a status](docs/reference/remote-desktop-api/0.8.21.md#sign-in-after-an-email-address-is-verified),
  and the person signs in with their password.
- **Supply deployment values for connection options.** Saved pipelines with
  unfilled example values fail validation, including the marked table name
  in the database sink example. Replace them before starting a run. Finish
  interrupted runs with their original plugin versions.
- **Register external payloads that a pipeline reads.** A digest alone
  cannot establish that the configured store holds the bytes. When a row
  names a payload with no current registration, or a value that is not a
  digest, the run records the refusal and continues. A step that reads the
  reference returns a row error through its `on_error` route. A row that no
  such step reads is delivered with its value unchanged. The decision stays
  fixed for that row, including after a resume. To process the row, stage
  the original bytes in that store and start a new run. Damaged or missing
  bytes for a registered payload still stop the run.
- **Finish interrupted runs with the release that started them.** Resume
  now checks the ELSPETH version recorded in the run manifest. A different
  release, an older manifest without that field or an uninstalled development
  build with an unknown version requires a fresh run. Check the audit trail
  for existing sink writes before restarting. A release mismatch alone leaves
  pending tokens and open sink effects unchanged when you abandon a run.
  The JSON preview reports the number of new abandonment records in
  `forecast_abandoned_tokens`. A null value means no sweep would run.
  After execution, `abandoned_tokens` counts the entire run.
- **Keep the passwords and `ELSPETH_FINGERPRINT_KEY` of a fingerprinted run until it has ended.** The ids of steps and the
  configuration hashes of a run are made from the options, with a fingerprint in the place of each credential. A resume
  with another password for which a fingerprint was recorded is refused. A resume with another key is refused too if a
  step, source or output has an option under a
  credential-like name, such as `api_key` or `customer_key`, a database URL with a password, or a web address with a
  credential in its query. Setting a key for a run that started without one counts as another key. The refusal names the
  steps and options, and with the old values `elspeth resume` finishes the run. A Web run that the server would continue
  with another password for which a fingerprint was recorded, or another key, ends and has to be run again. Before you
  change the key, let interrupted runs finish. In developer mode without a fingerprint key, a changed password in a
  database URL is not noticed during resume.
- **Set `ELSPETH_FINGERPRINT_KEY` for a fixed address with a credential in its query.** The run settings and the step
  configuration record the `url` of `web_scrape` and `blob_fetch`, the `endpoint` of an Azure `llm` step and the
  `environment_url` of Dataverse as the steps record their requests: the host and the path stay readable, and a
  fingerprint stands in the place of a value such as `api_key`, `sig`, `jwt` or the `code` of an Azure function. Without
  the key, such a run is refused before it starts. An address without a credential needs no key and is recorded without its `#` part.
- **Move a function key or `jwt` from the `query` options of `web_scrape` into its fixed `url`.** The options `query` and
  `query_fields` refuse them, like every other credential name. An ordinary `code`, such as `code: US`, is accepted.
- **Check provider text blocks used by the Composer planner.** Each text
  block must contain `type: text` and a string `text`. The optional
  `cache_control` may be null or use `type: ephemeral` with an optional
  `ttl` of `5m` or `1h`. Configure the provider or adapter to omit other
  fields. The planner rejects the entire response if a block contains
  unsupported fields, even when it includes a valid final proposal. The
  existing retry limits apply. A retry can incur another provider charge.
- **Recover an unavailable Composer draft before editing.** If the current
  saved graph cannot be opened, the turn stops before calling the planner.
  Copy any unsent text from this tab before reloading. Choose **Recover
  draft** to confirm the offered earlier version, or start an empty draft
  when no editable version exists. Session history is retained. Unavailable
  versions cannot be selected for restoration. Check the restored graph
  before sending your message again.

  API clients reading the current state can receive HTTP 409 with
  `composition_state_unavailable`. Use its `revert_target` and send the
  unavailable version's `state_id` as `expected_current_state_id` on revert.
  Reload and confirm again if the current version has changed. A turn that
  encounters this condition reports `stored_graph_unavailable` in its
  integrity error.
- **Recheck Textract runs used for replay.** After bucket verification,
  `aws_textract_document_analysis` records connection failures and timeouts
  during submission and polling with the attempt they belong to. Earlier
  readers may refuse these records. If an archive lacks the association,
  keep it for inspection and run the source pipeline again to produce
  replayable evidence. Do not infer an association from call order.
  When the worker finishes successfully but the engine times out waiting
  for delivery, the failed attempt records `BatchDeliveryTimeout`. Replay
  checks the recorded calls, then repeats the timeout and any retry.
  If the worker had yet to confirm completion when the wait expired, that
  timeout remains unavailable for replay. Verify still uses live outcomes,
  which can differ from the original run.
  The `aws_textract_document_analysis` plugin hash changed. This version
  cannot resume, replay or verify a run that used the previous plugin hash.
  Complete those operations before upgrading, or run the pipeline again
  with this version to create a new source for replay and verification.
- **Review CSV inputs and finish interrupted source runs before upgrading.**
  Local and Azure CSV now accept up to 1,000,000 decoded characters per
  field and 10,000,000 per record. Very wide records can exceed the new
  limit. Split them upstream. S3 keeps its configured record limit.
  A complete oversized data row follows `on_validation_failure` and
  reading continues when the next record boundary is known. The S3 record
  limit remains a hard stop. Dataverse now retains nested values in
  quarantined rows. The CSV source also gives shorter instructions for
  reviewing a staged source in Composer. The `csv`, `azure_blob`, `aws_s3`
  and `dataverse` source plugin hashes changed. Runs admitted before the
  plugin hash change refuse to resume.
- **Review consumers of plugin diagnostics.** For Azure AI Search, a
  skipped result without an identifier records `key_count` in place of
  key names. Other skips can carry `id_status` in place of an invalid,
  redacted or oversized identifier. The identifier limit is 256 bytes
  including JSON encoding. For `batch_replicate`, the first 512 invalid
  rows have individual diagnostics. A larger batch reports the number of
  additional entries in `row_errors_omitted` or `quarantined_omitted`.
  Every invalid member still receives its disposition.
- **Check image provider responses and projected JSON fields.** A response
  to an image request that cannot be inspected for recording is refused.
  Check the provider's response format before retrying. In
  `blob_json_expand`, integers over the decoder's digit limit and projected
  text or numbers outside the canonical JSON range follow the transform's
  error route. Correct those values in the source document.
  The `blob_json_expand` and `batch_replicate` plugin hashes changed.
  Runs admitted before the plugin hash change refuse to resume.
- **Check call and error evidence before replay.** When Dataverse explicitly
  marks a page as final and its paging cookie cannot be encoded, the run
  can use the rows. The audit record preserves the request and marks the
  response as never stored. Verification cannot reproduce that response.
  An unusable continuation or a page too deeply nested to load stops the
  read and records the failed fetch. Correct the upstream response or
  simplify the query and start a new run if you need a complete archive.
  Textract service error codes containing invalid Unicode are recorded as
  `unknown` and treated as nonretryable.
  A plugin declaration violation with unencodable details still fails the
  run. Its audit record carries a null `payload` and
  `payload_unavailable: unencodable_text`. Fix the plugin and rerun.
- **Finish cloud sink runs before upgrading.** The `aws_s3` and
  `azure_blob` sink plugin hashes changed. Both reject object sizes outside
  the exact integer range of the audit record. Readable CSV disposition
  evidence now compares typed gate rows using the pipeline's row hash.
- **Finish runs that use source snapshots with the build that started
  them.** Snapshot version 2 records substitutions for values that cannot
  be stored as JSON in rejected rows. This build refuses version 1
  snapshots and checkpoints with numbers outside the finite range.
  Keep the original evidence and start a new run from the source.
- **Check nested collectors.** A successful collector inside another scope
  or a branch ending at a coalesce or row union must return exactly one row
  per enclosing member. Use a single summary such as `batch_stats` without
  `group_by` and move replication after the merge. Configurations that
  declare multiple outputs are rejected during validation. The runtime
  checks the actual row count before releasing the result. Top-level
  collectors can still return multiple rows.
  Custom transforms that do not inherit from `BaseTransform` must declare
  `flush_may_emit_multiple_rows` on the configured plugin. Set it to
  `True` if a batch flush can produce more than one row and `False` otherwise.
- **Finish interrupted collector runs before upgrading.** A successful flush
  now records a hash of the ordered child IDs and payload references along
  with the member and output counts. Earlier count-only records cannot prove
  the original output order. Use the build that recorded the run to finish
  it. This build refuses to resume a pending release or replay a flush from
  those records.
- **Recheck `web_scrape` selectors and Markdown output.** Extraction and
  pagination now parse HTML with lxml. Omitted end tags can change which
  sibling a selector matches, and a fragment can now match `body > p`.
  Review saved pages before comparing output hashes or resuming collection.
  The new Markdown converter changes whitespace, lists, tables and link
  formatting. It keeps destinations even for links inside code.
  Pages exceeding the tree or conversion limits produce a row error. Request
  a smaller page, or choose text output for a Markdown conversion limit.
- **Sessions epoch 85 and Landscape epoch 56.** Sessions epoch 85 records the
  version of the credential check as 3 and stores advisor checkpoint records
  without `email_redactions`. Epoch 84 records
  the operation that every completed web Composer tool call was admitted as.
  Private tool records use `composer.private-tool-evidence.v2` and describe
  that operation in `admission`. Stored tool records, pipeline dispatch
  records and `composer_tool_effect_receipts` name it with the new
  `admission_reference`. Every successful call has a reference. It is null
  for a call that was refused before its arguments were read, or that never
  completed. A stored call that only staged a proposal carries
  `staged_proposal_id`.
  A pending proposal keeps the admission of the call that made it
  (`tool_proposal_created.v2`) or its reference
  (`pipeline_proposal_created.v4`). Accepting an ordinary proposal runs only
  that same change, and its accepted or automatically rejected record keeps
  the operation the acceptance ran. The proposal events API omits this
  evidence. Keep earlier private evidence with the application that recorded
  it for reinspection.
  Do not reconstruct admission from old arguments. Epoch 83 records
  the tools required by each post-call hint and omits hints from stored
  source and sink inventories. Epoch 82 records shared pipeline imports,
  their files and publication attempts in `shared_imports`,
  `shared_import_files` and `shared_import_attempts`. The current schema
  retains the Composer tool effect receipt table
  (`composer_tool_effect_receipts`) introduced in epoch 80 and the two
  indexed keys for replaying private Composer evidence introduced in epoch 81.
  ELSPETH refuses Sessions stores from earlier releases on open. It also
  refuses epoch-80, epoch-81, epoch-82, epoch-83 and epoch-84 stores from
  earlier 0.8.21 builds.
  Preserve the old store with the application that recorded it and provision
  a new epoch-85 Sessions store. There is no migration. Start new conversations
  in the new store.
- **Text is no longer hidden for the words around it.** The credential check
  looks for known credential formats, best effort: provider and cloud key
  formats, private keys, credentials in URLs (database addresses also with a
  driver, such as `postgresql+psycopg://`, and `mariadb`, `mssql`, `redis` and
  `amqp` addresses, encrypted ones included), and fields whose name is a credential name. Text beside a word such as "password" or "token", e-mail
  addresses, phone numbers and other shapes of personal data are no longer
  hidden in stored records, in advisor requests or in advisor notes. A file,
  table or column name of that kind can be written by an output. A password in
  a connection string of `key=value` form is no longer recognised in text; use
  a secret reference. The advisor checkpoint record and its log event no longer
  carry `email_redactions`.
- **Update Composer clients and custom plugins.** The `list_sources` and
  `list_sinks` tools omit `composer_hints`. Request hints for the chosen
  plugin with `get_plugin_schema` or `get_plugin_assistance`. Custom plugins
  must supply `ComposerHint` objects for static and post-call hints and
  declare the tools each hint requires. Model and MCP clients continue to
  receive applicable hints as text.
- **Update in-process Composer callers.** Pass `UserMessage`,
  `AssistantMessage` or `SystemMessage` records from
  `elspeth.contracts.composer_messages` for conversation history. The
  Python service no longer accepts history dictionaries. Preserve the
  original user message ID and mark human text with `user_authored=True`.
  The Web API still exchanges JSON.
- **Start new standalone Composer MCP sessions in a fresh scratch directory.**
  Keep earlier `*.events.jsonl` files with the release that recorded them.
  The integrity check refuses an earlier file that has a successful
  `set_pipeline` call, because its record has no ordered arguments.
  The [sidecar verifier](docs/guides/composer-mcp-lifecycle.md#tool-call-records)
  requires the result form on each record. It refuses an earlier or mixed
  history. The Web Sessions database is separate from these files.
- **Use the matching release to read saved evaluation data.** The SQLite
  decoder checks stored tool invocations. For an evaluation of the
  messages API, capture a fresh response with tool rows included. A listed
  result may contain rendered hints. Its stored hash identifies the original
  result in Sessions.
- **Preserve the old Landscape store and provision a new epoch-56 Landscape store.**
  Epoch 56 records a source that was not read to its end as `cut_short` in
  `run_sources.lifecycle_state`, and the validation error that says why in
  `run_sources.cut_short_error_id`. The state `loaded`, which no run recorded, is
  gone. The stored copy of a source's rows (`snapshot_for_resume`) also records
  whether the source was read to its end.

  Epoch 55 has these changes:
  - A run that is being prepared keeps its hold on stored payloads for as long as it makes progress.
  - Each attempt of a row at a node records the attempt at which that piece of work began. The audit export carries it
    as `claim_first_attempt` in each `node_state` record. A retry keeps the number; when the row is taken up again at
    the node, it is the number of the new attempt.

  Epoch 54 links pending sink work to the decision that routed the row.
  Recovery checks the original decision and the recorded error before
  releasing the row. Epoch 53 added the payload ledger. Preserve that
  ledger and its payload directory with the database that owns them.
  ELSPETH refuses epoch-51 Landscape stores, including those from 0.8.20,
  and epoch-52, epoch-53, epoch-54 and epoch-55 stores from earlier 0.8.21 builds. Adding
  indexes cannot supply the run policy, call timing, payload records,
  journal offsets or original routing evidence.
  Preserve and replace earlier development stores missing either the group
  release index (`ix_group_records_closed`) or the retry index
  (`ix_scheduler_events_requeue`), even if the epoch number matches.
  This authorizes no migration, reset, restamping or downgrade.
- **Review transform failure records with the release that wrote them.**
  Batch members and the failed transform now share the recorded error
  details. When the audit limits omit a subtree, its marker identifies
  the limit and gives the path when available. Check for
  `__evidence_redacted__` before relying on nested fields. A
  `__non_canonical__` record carries the serialization diagnostic.
  This release refuses earlier error records containing a Python
  representation. Finish interrupted runs before upgrading.
- **Update failure comparisons.** For a transform failure discarded or routed
  to an error sink, and a batch failure sent to a named sink, `error_hash`
  uses the first 16 hex digits of the SHA-256 digest of the recorded UTF-8
  reason text. Compare the stored text when checking a new outcome. Older
  hashes can differ and remain unchanged. An `expand_width_exceeded`
  refusal still hashes the Python rendering of the reason. It has no
  transform error row to compare.
- **Review the size of transform diagnostics.** One error reason, one
  success reason and one completion context may each hold 1 MiB of ordinary
  detail. In an error reason above that, `budget` markers replace the largest
  top-level values until the rest fits. A single text above 256 KiB is also
  replaced by a marker. A success reason or context above the limit now fails
  that row, batch or group through its error route, and the run continues. The
  context of an error is replaced by a note instead, so the error keeps its
  cause. An aggregation stores its own context, so it does not check the one
  its transform returns. These lists do not count
  toward the limit and are stored in full: the missing fields of a JSON
  expansion, the colliding fields of a JSON or CSV expansion, field changes
  that name fields of the row, unscanned field warnings, quarantined batch
  positions, rejected LLM attempts and pagination pages.
- **Read omission counts in batch diagnostics.** The shipped batch transforms
  store at most 512 `row_errors` and report the rest in `row_errors_omitted`.
  Other sampled lists use the same `_omitted` suffix. A configured baseline
  label above 200 characters is cut in the error, with a note of its length.
- **Check custom transform error details.** Return a dictionary with string
  keys and a valid `reason`. Use dictionaries for nested mappings and
  materialize set views such as `dict.keys()` as lists. The root fields
  `repr`, `representation`, `serialization_error` and `__non_canonical__`
  belong to the recorder. The key `__evidence_redacted__` is reserved at
  every level. Unsupported shapes and reserved fields stop the run.
- **Provision a matching payload store.** Stop all users of the old store.
  Preserve it alongside its original databases and application. Move it
  aside before provisioning a new store, including when you use the default
  `.elspeth/payloads` path. A nonempty directory without a matching store
  identity cannot be used. A payload directory belongs to one Landscape
  database. If several pipelines with separate databases run from one folder,
  give each its own `payload_store.base_path`: with the default they would
  share one directory, and every pipeline after the first is refused. If you
  delete a database, delete its payload directory with it. Restore matching
  components together from a verified backup. Old share links stop working at
  upgrade and library entries do not carry over.
- **Plan space for payloads on shared network storage.** On Amazon EFS and
  Azure Files neither `elspeth --managed purge` nor
  `elspeth --managed reconcile-payloads` removes a payload file in 0.8.21.
  Each stops with exit code 1 and the message `A managed store needs local
  ext4, XFS or Btrfs storage`, and changes nothing. The payload folder there
  keeps growing: plan space for it and watch its use. Removal on shared
  network storage is planned for 0.8.22. Local ext4, XFS and Btrfs stores
  are not affected.
- **Upgrading from 0.8.19 or earlier: apply the 0.8.20 and 0.8.19 upgrade
  notes first.**
- **Finish or abandon interrupted runs before upgrading.** Resuming a run across
  a release is not supported. Before upgrading, use the earlier application to
  finish interrupted runs and export what you need, including pipeline YAML.
  Drain in-flight web runs. Keep the earlier application available to read the
  original conversations.
- **Finish pending audit exports with the earlier application.** Keep that
  application to verify existing bundles. This release refuses
  `audit-export-v3` settings, bundles and pending exports. Remove an explicit
  `landscape.export.serialization_version` or set it to `audit-export-v4`.
  Update readers to use `audit_records.v4.jsonl` for CSV deliveries and to
  read the run's `rate_limit_policy` and each call's `limiter_wait_ms`.
  Record hashes change. Do not rename or relabel old exports.
- **Check database URLs.** Only `sqlite`, `sqlite+pysqlite`, `postgresql`,
  `postgresql+psycopg2` and `postgresql+psycopg` are accepted. For SQLCipher,
  keep the SQLite URL and supply the passphrase separately. On Azure Container
  Apps, specify connection options directly and remove `dsn` and `conninfo`.
  Blank query values are ignored.
- **Check SQLite file paths.** For writable unencrypted Landscape files and
  Web session files, use plain paths without query options or symlink targets.
  A CLI `database` sink still accepts `timeout` on a plain path. With `uri=true`,
  use a `file:` URI for options such as `cache`. ELSPETH refuses sink URLs
  that would append those options to the literal filename.
- **Review database audit records.** [Recorded URLs](docs/reference/configuration.md#database-urls)
  use the driver's public connection arguments, which can change configuration
  hashes. SQLCipher records the `file:` URI when it opens one. Update artifact
  readers to accept `db+quoted://` for percent-encoded table names and
  `db://` for plain names. ELSPETH refuses earlier noncanonical artifact
  locations. Inspect those records with the application that wrote them.
- **Check both [Composer routes](docs/reference/environment-variables.md#composer-models).**
  Startup stops if LiteLLM resolves a different provider from the one the
  model specifies. Use `openai/<model>` for a custom OpenAI-compatible
  endpoint. Correct or unset the variable named in a header error, including
  shared `OPENAI_*` and `LITELLM_*` settings.
- **Resolve conflicting LLM credentials.** Unset `AZURE_OPENAI_AD_TOKEN` if
  an Azure OpenAI Composer role uses an explicit endpoint key or an Azure
  `llm` source or transform supplies `api_key`. For a Bedrock source or
  transform with an explicit AWS access key pair, unset a nonempty
  `AWS_BEARER_TOKEN_BEDROCK`. These combinations now fail validation.
- **Check configured request headers.** Use printable ASCII with no leading
  or trailing spaces, including for API keys sent as headers. For
  [OTLP exporter headers](docs/guides/telemetry.md#otlp-exporter), use gRPC
  text metadata names. Remove `-bin` entries and resolve duplicates that
  differ only in case.
- **Expect addresses as given.** The record of a request and the recorded
  `Location` and `Content-Location` headers keep an address as given, without
  its fragment. The query is no longer written anew: `?q=a%20b` does not become
  `?q=a+b`, and an unescaped `:`, `,` or `;`, a name without `=`, an empty `?`
  and `&&` stay. An upper-case scheme stays too. `fetch_url_final` has the query
  as given.
- **Check URLs in input rows.** `web_scrape` and `blob_fetch` now reject
  malformed `url_field` values before DNS and route the row through
  `on_error` with cause `malformed_url`. Use `/` between path segments,
  encode spaces as `%20` and keep valid escapes unchanged. See the
  [correction examples](docs/reference/web-scrape-transform.md#url-origin-policy-and-query-parameters).
- **Review service rates and waiting times.** An entry without a rate now
  inherits `default_requests_per_minute`. Set `requests_per_minute: 60` on
  that service to retain its previous rate if your default differs. CLI
  pipelines use `rate_limit`. Web runs use the operator's `execution_rate_limit`.
  There is no default cap on waiting for capacity. This removes Textract's
  30-second default and its use of poll and request timeouts as wait caps.
  Set `default_limiter_wait_seconds` or a service's `limiter_wait_seconds`
  to a finite positive number of seconds to bound each wait. Provider
  timeouts exclude these waits, so elapsed wall time can increase.
- **Handle a wait refusal separately from a provider timeout.** A call that
  reaches its cap records `request_sent=false` and no provider latency.
  A transform routes `limiter_wait_exceeded` through `on_error` without a
  retry. Preflight and source refusals fail the run. Sinks follow their
  existing failure handling with evidence that this request was never sent.
  Power Automate adds the `limiter_wait_exceeded` failure code. Textract
  records zero attempts for a refusal before the first send.

- **Check LLM request budgets.** An unusable generation can now consume another
  provider request. The `retry.max_attempts` limit includes the first attempt
  and defaults to three, including for programmatic runs that omit settings.
  Set it to one to disable generation retries. Check call counts and charges
  before scaling up. A multi-query transform repeats only the affected query.
- **Use sequential queries for runs you plan to replay or verify.** Select
  `pool_size: 1` for multi-query LLM transforms and `concurrency.max_workers: 1`
  for the run. Replay and Verify refuse concurrent query pools before provider
  contact. Keep the original application for inspecting earlier captures.
- **Update call and page audit readers.** HTTP and LLM calls can have different
  outcomes for one request. A response can arrive successfully and its
  completion can still fail the declared output contract. Read each call's
  error category, reason and retry decision. When a pipeline client refuses
  a header before the first send, its call record has `request_sent=false` with
  error type `invalid_http_header_value` for HTTP or `InvalidHTTPHeaderValue`
  for LLM. A sink's `HeaderRetryNotSent` has `request_sent=true` because
  earlier attempts returned HTTP 429 or 503, listed in `prior_statuses`.
  Only the final retry was refused (`retry.request_sent=false`).
  Web scrape page records include `stop` and `link_evidence`, with
  specific `not_retained.*` reasons.
  On a failed walk, read the last attempt's delivered pages from
  `reason.response.pagination_pages`.
  A retained response header with non-ASCII bytes uses the marker
  `<not-retained-non-ascii-header-value>`. A call that loses exact header
  evidence cannot supply an exact replay. Existing records are unchanged.
  Recapture the run with the current application when the required evidence
  is missing.
- **Update HTTP client integrations.** Catch `HTTPResponseBodyRefused` for
  body limits and decoding failures in place of `HTTPResponseBodyTooLargeError`
  and `HTTPResponseEncodingLimitError`. Its reason distinguishes a malformed
  response from a local limit or policy refusal.

- ELSPETH checks individual session records only after the Sessions store passes the startup checks.
- Composer reads saved graphs using the current snapshot format. Sources are stored in the plural `sources` object. The reserved `source` column must decode to null. The single-source authoring form still writes a named entry in `sources`.
- Restore checks the snapshot's fields and their types, including the positive integer version, text metadata, and component records. An optional field whose writer omits `None` must be absent when it has no value. Required nullable fields still accept `null`. Partially configured graphs can still be saved and reopened when their fields have the current shapes.
- Inspect saved drafts and proposal snapshots with the earlier application before upgrading. For records that use the retired singular storage form or malformed fields, rebuild the graphs from their original authoring inputs in the new store. This release does not migrate stored graphs or refresh their hashes.
- A shared import with a non-text pipeline name returns HTTP 422 before creating the recipient's session.
- Web settings that authorise secret wiring (`secret_wiring_allowlist`) to an option a plugin declares as written to output, or to a key inside one, are refused when the settings load. Remove or retarget such a rule before upgrading.
- Textract replay refuses archives whose Textract calls were recorded before this release, because they carry no record of which in-flight call each follower joined. Re-run the original pipeline to produce a replayable archive.
- Execution refuses an existing unreadable saved graph with HTTP 500 (`audit_integrity_error`) before starting a run. A missing state still returns HTTP 404, and policy refusals for readable graphs keep their existing status.
- In an admitted Sessions store, a conversation with tool calls in an earlier format cannot be displayed or continued. Listing messages, sending a message or forking the conversation returns HTTP 409 (`session_conversation_earlier_release`). The banner offers to start a new session or open the pipeline's YAML view. Export still requires a readable pipeline that passes the export checks.
- A stored Composer tool call whose recorded hashes no longer match its stored content is reported as an audit integrity error (HTTP 500 `audit_integrity_error`) by the message listing and by fork, where the listing showed it as a normal result before.
- With `include_tool_rows=true`, the message listing's tool envelopes name their digests `stored_payload_hash`, `stored_display_arguments_hash` and `stored_display_result_hash` (on a fallback receipt, `stored_arguments_hash`, `stored_result_hash` and `stored_authority_arguments_hash`). API clients reading the earlier names must change.
- This release changes the plugin policy hash for deployments that authorise an affected plugin. For a web run in an admitted Sessions store, resume is refused with `POLICY_CHANGED` if the recorded plugin policy hash differs from the current one.
- Flat and stored semantic proposals with an explicit null metadata description are refused. Reconstruct a pending proposal that carries one before accepting it.
- MCP clients must inspect prompt targets again after a change, checkout or server restart before an exact substring edit.
- `change_substring` accepts only inline prompt targets. A stored or replayed call with a file target is refused at argument admission.
- Accepting a pending proposal whose tool is never staged for approval returns HTTP 422 (`proposal_tool_not_eligible`) and rejects the proposal; a repeat accept returns 409.
- Replay and verify refuse a run in which any quarantined source row needed a value replaced before it could be stored.
- Replay refuses a run if the `Link` header of a response names a next address with a cursor or credential name. This
  holds also for a row that succeeded and does not follow pages. Verify is not affected.
- Replay may refuse an older run whose stored validation diagnostic contains a raw NUL character.
- A CSV source whose header cannot be encoded as UTF-8 is refused when the source starts, before any row is read. JSON and JSONL rows with such a key are quarantined individually.
- Source schemas quarantine an otherwise valid row that contains text that is not valid UTF-8.
- The Composer no longer adds a required prompt-shield or content-safety control for you. An edit that would leave an LLM step without a control this deployment requires is refused and changes nothing, both when it is proposed and when the proposal is accepted, unless that step already lacked the control before the edit and the edit does not widen that gap. The refusal lists each control the edit leaves missing, its role and plugin, and how many LLM steps are uncovered where the edit opens or widens a gap. Accepting such a proposal returns HTTP 422 (`proposal_required_controls_changed`), rejects it and applies nothing; ask the Composer to propose the change again with the control. A step that already lacked the control does not block other edits, and neither does a required control that has no plugin available in this deployment; in both cases the run is refused before it starts. Earlier releases inserted the missing control steps into the edit. A single change staged before the session had a saved state is now refused as stale (HTTP 409 `proposal_base_state_changed`, the proposal stays pending) once a state exists, before it runs, instead of failing later at commit.
- **Accepted prompt reviews can open again after the upgrade.** The review of an LLM step now also covers what the step
  sends beside its prompt text. An earlier acceptance no longer counts for a step with `queries`, lookup data, image
  columns, answer fields or a prompt that reads the whole row, nor for a prompt held in a file when the step declares
  `required_input_fields`. The run waits until the user has answered the new card.
- **Accepted prompt-shield decisions open again after the upgrade.** The warning and decision follow every way into an
  LLM step. The card names the upstream steps, prompt shields and fields they check, direct sources, and merged branch
  order. The decision covers these steps and links, not their options. Answer each open card before starting the run.
- If a pipeline in an admitted Sessions store contains a review of a control that an earlier Composer version added automatically, operations on that pipeline return HTTP 409 (`session_conversation_earlier_release`). This affects messages, review decisions, proposal acceptance, validation, execution, approval requests, prompt file saves, YAML export, library publication, marking the session ready for review and the audit-readiness view. Forking, reverting and attesting a review return HTTP 409 when the selected version holds such a review. Sending a message and reverting are also refused while such a review awaits a decision. Start a new session to continue. This release does not migrate those reviews.
- SQLite databases ELSPETH writes now use full synchronous commits, so SQLite writes may be slower on slow disks. A sessions database that cannot be set to full sync refuses to start, naming the setting. The Azure Container Apps acceptance checks accept PostgreSQL database URLs only. Full sync changes no stored data.
- This release does not migrate or clean up records stored by earlier releases. These upgrade notes list the stored records it refuses.
- **Replace directory-based purge jobs.** Disable old jobs before upgrading.
  [Enroll a fresh deployment](docs/runbooks/database-maintenance.md#payload-retention)
  before its first run if you need purge. Shared storage is excluded. Use
  `elspeth --managed purge --settings settings.yaml --dry-run` to preview.
  Both retention settings require positive days. Only the pipeline's
  `payload_store.retention_days` sets the default cutoff. Use a positive YAML
  integer such as `90`. Replace quoted numbers, floats and booleans before
  running with these settings. Cleanup is manual.
  Library callers must use the deployment-bound API in `elspeth.core.retention.purge`.
- **Check configured JSONL journal paths before recovery.** Confirmed purge
  and `resume`, `export-resume` and `abandon` with `--execute` now recover
  and write the configured journal. If a `--database` override would direct
  two different databases to the same journal, use settings for the intended
  database and its own journal. Keep [matching journals with each backup](docs/runbooks/backup-and-recovery.md#cli-change-journal-backup-and-restore).
- **Finish exports before retiring payloads.** Once purge marks an expired
  run, ELSPETH refuses resume, copying payloads for replay or verification,
  and restarting the audit export. Another holder can keep the same bytes.
  An interrupted export may require a new run from the original source.
  Check partial progress before retrying. Pending work keeps its original cutoff.
- A Dataverse write already recorded as UNKNOWN before upgrading stays UNKNOWN when its run is resumed. Start a new run of the affected pipeline to perform the write.
- A sink that declares `FreshMemberReconcileCapability` must implement `reconcile_fresh_member_effect`. Preflight refuses a sink that does not, before the run starts.
- CI no longer runs on pushes to `release/**`. A release pull request into main runs CI when it is marked ready for review or labelled `ci:run-release`. The required `CI Success` check fails unless every gating job succeeded, and required checks test the exact head commit they report on. Runtime behaviour does not change.
- `scripts/check_contracts.py` (and the `check-contracts` console script) exits 2 unless given a census base (`--census-base REF`, for example `"$(git merge-base HEAD refs/remotes/origin/main)"` as CI and the full-suite gate use) or `--no-census-base` to skip the increase-reason ratchet. The full-suite gate's contracts stage fails when `refs/remotes/origin/main` cannot be resolved.
- Resume, export, run diagnostics and the lineage analyzer refuse stored lineage that this release would not write,
  with an audit integrity error that names the run and token. Run diagnostics for a run with one such frame now fail
  as a whole instead of showing the frame as stored. `can_resume` raises that error instead of returning a result.
  Minting a token from a parent whose stored lineage has a gap stops with the same error.
- Resume refuses a stored group loss filed under a different coalesce or collector than the one that owns the group,
  and a stored member key that is empty or not text. No release writes either.
- A run interrupted after a nested group failed, which earlier releases refused to resume, now resumes and settles the
  enclosing member.
- ELSPETH now requires Python 3.14: `requires-python` is `>=3.14,<3.15`, so an installer refuses Python 3.15 or later
  instead of failing partway through on a missing wheel. A `.python-version` of 3.14 makes `uv` choose 3.14 for the
  project on a host whose newest interpreter is newer.
- `elspeth-lints check` no longer accepts `--rule-set`. The option was parsed but had no effect; remove it from any
  command line that passes it (passing it is now a usage error, exit 2). Rule selection is unchanged: `--rules`.
- A stored planner contract card written by a 0.8.21 release candidate is refused; start a new session.
- In an admitted Sessions store, a session with a source data-contract card from 0.8.19 or 0.8.20 stays readable but
  cannot be used further; start a new session.
- **A row that does not fit the schema of its output no longer ends the run.** Such a run ended with exit code 4 and
  wrote nothing. Now the row goes to the `on_write_failure` output, or is dropped if that says `discard`, and the other
  rows are written. Read the closing line and the exit code. If at least one row was written where it was meant to go, a
  run with dropped rows is `completed_with_failures` with exit code 1, and one whose refused rows all went to the
  `on_write_failure` output is `completed` with exit code 0 if nothing else failed. If every row was refused by its output, the run is
  `failed` with exit code 2, also if the `on_write_failure` output took them all. If each row must be kept, set
  `on_write_failure` to an output with `schema: {mode: observed}`, or `require_all_rows: true` on a CSV output, which
  still ends the run at the first refused row.
- **A run can now end with exit code 1 where it ended with 0.** This concerns a row that failed at a step, that the
  `on_error` output refused, and that the `on_write_failure` output of that one took. It counts as failed, and no longer
  as sent to a fallback output, so the run is `completed_with_failures`.
- A source file without a column named in `guaranteed_fields` no longer ends `elspeth run` with exit code 4. Its rows go
  where the source's `on_validation_failure` says. If that leaves no row, the run ends with exit code 0 and an empty
  output. A script that relied on exit code 4 must read `discarded_by_source` in the `run_completed` event, or check the
  output that takes the rejected rows.
- A row without a field that a step's own `guaranteed_fields` promises no longer ends `elspeth run` with exit code 4. The
  row goes where the step's `on_error` says, and the run ends with exit code 1. If no row got through and `on_error` names an
  output, it ends with exit code 2. Set `on_error` to an output if such rows must be kept. A collector that released such a
  group, with exit code 0, now fails the group: exit code 1, or 2 if no other row got through.
- A value that an expression makes may be at most 4,194,304 characters or items longer than the longest value it is made from,
  and a product of whole numbers may have at most 4,300 digits. Otherwise the row goes where `on_error` says. This includes
  joining two texts that are both longer than that. Keep such parts in separate fields.
- A `text` or `blob_rows` source whose schema names a guaranteed or required field that the source does not have is
  refused by `elspeth validate` and before a run. Remove the field from the schema.
- The plugin hash of every source except `null` changed. Runs admitted before the change refuse to resume.

#### Composer tool and planner codes

Tool arguments are checked against the declared schema before dispatch.
Read `error_code` and the ordered `validation_errors` entries on a rejection.
Each entry identifies a location, a short message and a failure type. An
empty location refers to the entire arguments object. A `repair_instruction`
is optional. Do not depend on the previous message text or on receiving
advice for every error. Change only the reported fields and resubmit.

A blank `set_metadata` name now reports `invalid_metadata_name` at
`patch.name`. The proposal API still rejects the proposal with HTTP 422
and now names the nonblank field requirement. For MCP, check `isError`
before using a result. An argument refusal does not advance the graph.

Use the exact wire values below when reading new tool refusals and planner
attempts. The Python enum member names stay the same. Update comparisons,
dashboards and saved filters before upgrading. Four tool codes now share
the existing spelling for the same refusal. Schema shape and bound errors
still have distinct audit categories.

Current typed readers reject the previous spellings. Archived chat evidence
and evaluation captures keep the strings as written. Group reports by
release when comparing them. Current planner triage groups unfamiliar
historical codes under `other`. HTTP status and progress reasons are unchanged.

| Scope | Previous value | 0.8.21 value |
|---|---|---|
| Tool | `SCHEMA_VALIDATION` | `schema_validation` |
| Tool | `DISCOVERY_ONLY` | `discovery_only` |
| Tool | `DUPLICATE_RESOLVED_INTERPRETATION` | `duplicate_resolved_interpretation` |
| Tool | `RATE_CAP_PER_TERM` | `rate_cap_per_term` |
| Tool | `RATE_CAP_PER_SESSION_DAY` | `rate_cap_per_session_day` |
| Tool | `BLOB_QUOTA_EXCEEDED` | `blob_quota_exceeded` |
| Tool and planner | `DISCOVERY_NO_GAIN` | `discovery_no_gain` |
| Tool | `TERMINAL_CALL_NOT_ALONE` | `terminal_call_not_alone` |
| Planner | `CANDIDATE_CONSTRUCTION_ERROR` | `candidate_construction_error` |
| Planner | `COMPLETION_TOKENS_EXCEEDED` | `completion_tokens_exceeded` |
| Planner | `COMPOSITION_EXHAUSTED` | `composition_exhausted` |
| Planner | `CONTEXT_BUDGET_EXHAUSTED` | `context_budget_exhausted` |
| Planner | `COST_CAP_EXCEEDED` | `cost_cap_exceeded` |
| Planner | `COST_UNAVAILABLE` | `cost_unavailable` |
| Planner | `DECLINED` | `declined` |
| Planner | `DISCOVERY_CYCLE` | `discovery_cycle` |
| Planner | `DISCOVERY_EXHAUSTED` | `discovery_exhausted` |
| Planner | `MALFORMED_RESPONSE` | `malformed_response` |
| Planner | `PROSE_REPLY` | `prose_reply` |
| Planner | `PROVIDER_CALLS_EXHAUSTED` | `provider_calls_exhausted` |
| Planner | `PROVIDER_ERROR` | `provider_error` |
| Planner | `REPAIR_BLIND_REPEAT` | `repair_blind_repeat` |
| Planner | `REPAIR_EXHAUSTED` | `repair_exhausted` |
| Planner | `REQUEST_BYTES_EXHAUSTED` | `request_bytes_exhausted` |
| Planner | `RESPONSE_TRUNCATED` | `response_truncated` |
| Planner | `TIMEOUT` | `timeout` |
| Planner | `TOOL_CALLS_EXHAUSTED` | `tool_calls_exhausted` |
| Planner | `VALIDATION_FAILED` | `validation_failed` |

### Added

- `elspeth --managed reconcile-payloads --settings settings.yaml` reports
  payload files and temporary files in an enrolled local payload folder that
  no ledger record accounts for. Such files can remain when a run stops
  unexpectedly, and purge does not find them. The command changes nothing
  unless `--delete` is given; removal asks for confirmation unless `--yes`
  is added. It leaves any file changed within `--min-age-hours` (default 24),
  any file that a run still live in the store may have written, any file a
  run has recorded and any name it does not recognise. It never removes a
  file whose time falls outside every period in which a run recorded in the
  database was executing; it counts and explains such files. When any
  unrecorded file is newer than every run recorded in the database, which is
  how a folder looks to an older copy of its database, `--delete` removes
  nothing and exits 1 unless `--database-is-current` is also given, and
  `--yes` does not imply it. Known limit: on a restored or copied database,
  payloads recorded by the newer copy in about the first 380 seconds after
  the copy was made cannot be told from leftovers, so do not use `--delete`
  there until the newer copy is given up. The
  database and the payload folder must come from the same backup moment:
  after a point-in-time recovery of the database alone, files recorded since
  that point look unrecorded. Known limit: on shared network storage (Amazon
  EFS, Azure Files) neither the managed purge nor this command removes
  payload files yet, so expired and unrecorded files stay there. This is
  planned for the next release. A run that stores the bytes of a file under
  removal waits for as long as the command works on it, and then stores them
  again. If the command was killed before it finished the removal, the run
  stops after about 30 seconds with an error that names the command to run
  again. Then resume the run if it had finished
  reading its source (as with `snapshot_for_resume: true`); otherwise start
  it again. The
  command finishes the one file it has begun before it returns, also after
  contention or a commit it could not confirm, and otherwise names the file.
  `purge` and `reconcile-payloads` treat a lost terminal (SIGHUP) as a
  request to stop at a safe boundary. Removals
  are recorded in the audit as purge removals are. See
  [Remove files that no record accounts for](docs/runbooks/database-maintenance.md#remove-files-that-no-record-accounts-for).
- `elspeth --managed purge` and `elspeth --managed reconcile-payloads --delete`
  also work in a container, whose image has no `/etc/machine-id`. The payload
  folder must be on a mounted local ext4, XFS or Btrfs volume. If the kernel
  does not show the process its own identity, the command stops before it
  retires or reserves anything, so no run has to wait for it.

### Changed

- **Breaking change.** Every gate requires `on_error`. Without it, one row
  that a gate could not judge used to end the whole run. A condition that
  fails on a row or returns an unknown route or null now sends only that
  row to `on_error`. That includes a blank cell in the column that the
  condition reads, and a value that no route names. Other rows continue. If
  some succeed, the run ends `completed_with_failures` (exit code 1).

- An output write makes at most one checkpoint, however many rows it holds.
  Before, `checkpoint.frequency: every_row` made one after every row and
  `every_n` one at every multiple of N, each with a commit of its own that
  waits for the disk. The checkpoint is made at the first row of the write
  that is due. A resume after a crash finishes the same rows as before,
  because finished rows are recorded with the write and not in the
  checkpoint. The settings and the stored form of a checkpoint do not
  change. A run now stores fewer checkpoints, and their numbers, which go on
  counting rows, have gaps.
- An output write reads the origin of its rows, acquires their payloads and
  locks their records in pages, not one row at a time. The order of the
  locks and the checks of each row do not change.
  It syncs every payload file, and each payload directory once for the whole
  write, before the ledger records any of the payloads.
- Recording a source row verifies and renews the leader's seat once at the
  start of its transaction and once at its end, not before each step.
- A transform that changes the fields of its rows records each output
  contract once for each worker, not with every row.
- A running pipeline registers each payload in the same transaction as the
  row or record that refers to it. On the pinned linear workload a row costs
  124 statements and 12 commits on SQLite and 95 and 12 on PostgreSQL; on
  the fork workload it costs 524 and 50 on SQLite and 391 and 50 on
  PostgreSQL. A row late in a long run costs what an early one does. A
  payload that the ledger holds for other runs only, as in a second run over
  the same data, takes one short transaction of its own when the run stores
  it, so that a purge leaves it in place until its row is recorded. The
  attempt of a payload is recorded once, already sealed, in the commit that
  records its row, and a new digest is recorded as active with one decision
  event. A write whose transaction does not commit leaves no ledger record.
  If the process stops after it has written a payload file and before that
  commit, the file can stay in the payload directory with no ledger record;
  no record refers to it, and `elspeth --managed reconcile-payloads` lists
  and removes such files. Writers that store the same new payload at the
  same time share one digest record, also on a payload directory that
  several hosts mount. Preflight staging, operation-scoped writes and the
  adoption of a payload that another process registered keep the two-step
  registration.
- Ctrl-C and a termination signal pause a run on the command line and fail no
  row. `elspeth run` and `elspeth resume` end in order with exit code 3 and
  the status `interrupted`, as before. The row that was in work used to fail
  as cancelled; it is now kept undecided, and `elspeth resume` runs it through
  its steps again, so a step that had already finished for that row is called
  once more. When the run can be resumed, the report counts these rows as
  `Rows in work, waiting for resume` and prints the resume command. That is
  the case when every source had been read to its end, or holds a snapshot
  (`snapshot_for_resume: true`); a run that stopped in the middle of a source
  without one cannot be resumed, and the report then says how many rows were
  in work and why a fresh run is needed. A second signal still ends the
  process at once, except while another program holds the database. A second
  Ctrl-C then ends the wait, on SQLite and on PostgreSQL, and the command
  usually ends within five seconds. The run is recorded as `interrupted` if the
  lock is free by then. Otherwise its record stays `running`, as after a lost
  process, and a resume is accepted once the ended process no longer counts as
  working on the run, at most 80 seconds later. The command says so.
  It is not recorded as `failed`. A third Ctrl-C ends the process. The same
  holds until the run has recorded its end: a stop that finds the finished run
  waiting for its last writes leaves them their time, and the run then ends as
  complete. This holds for a cancel in the Web interface too. The export of
  the audit record comes after that: one Ctrl-C ends it, and
  `elspeth export-resume` finishes it. A follower
  started with `elspeth join` leaves its row to the run, as before, and one
  Ctrl-C ends it also while it waits for the database. A cancel in the Web
  interface stays final.
- LLM transforms record rejected attempts by call ID and reason on recovery
  and failure. Empty or malformed replies and invalid structured output can
  be retried. A length stop is retryable only for declared structured output.
  A provider refusal or content filter ends the query. See the
  [retry and audit examples](docs/guides/data-trust-and-error-handling.md#real-example-from-llmtransform-multi-query-strategy).
- HTTP clients check the complete encoded body, including each gzip member.
  A response without content by HTTP definition skips body decoding.
  Blob fetch requires a content-bearing success status, even for an empty blob.

- CI: release branches run CI on demand (ready for review, or the `ci:run-release` label on a pull request into main); `CI Success` requires every gating job to succeed; required checks run on the exact commit they report on.
- CI: an update to a draft release pull request into main (a push, an edit, or a label other than `ci:run-release`) starts no CI, CodeQL or judge-gates job, and its checks show as skipped. Ready for review or the `ci:run-release` label still runs release CI. A push to a draft release pull request still cancels a release CI run in progress for an earlier head; its other updates do not.
- CI: when a full CI run passes, `CI Success` posts the commit status `release-qualified` on the commit it tested.
- CI: release CI checks that the lean PostgreSQL install profile installs from the locked, hashed dependency set in an isolated environment, and that the installed package, web application and CLI start without development packages.
- CI: the Integration job runs without provider credentials and excludes the long engine sweeps, which run in the test shards; an empty Integration selection now fails.
- Tests: the composer test helper gives each service its own file-backed session database.
- Scripts: `scripts/worktree-cleanup.sh` takes a repeatable `--branch NAME` filter that limits every action to the named branches. A relative `--path`, or a `--path` or `--branch` that matches nothing, is refused with exit 2, so repeating a filtered run after it has acted also exits 2. A worktree on `main`, `master`, `release/*` or `integration/*` is always kept (the new `PROTECTED` class). An empty `.env` no longer holds a tree. A run with no chosen base prints a warning.
- Scripts: `scripts/worktree-cleanup.sh` takes `--link-node-modules`, a repair-only mode beside `--link-venv` that symlinks the main checkout's frontend `node_modules` into worktrees that lack it. The run is refused with exit 2, and nothing is linked, when a worktree's `package-lock.json` is not byte-identical to the main checkout's; an existing `node_modules` directory is never touched. A symlinked frontend `node_modules` no longer holds a landed worktree, and `.gitignore` now ignores a symlinked `node_modules`.
- Scripts: `scripts/worktree-cleanup.sh --execute --delete-branches` now refuses to run (exit 2) unless `--branch` or `--path` names what to delete; an unfiltered dry run still previews worktree removals and notes that branch deletion needs a filter. An IGNORED worktree shows `-` under AHEAD and its item count on the holds line, and an ignored directory that contains only directories no longer holds a tree.
- Scripts: `scripts/worktree-cleanup.sh` now counts a branch as landed only when its tip is reachable from the base and off the base's first-parent chain. A branch cut from the line with no commits of its own (or landed by fast-forward) now classifies FRESH and is kept; a fast-forward landing is removed only with a `--superseded` verdict. Merged local branches with no worktree are listed as LANDED-REF and are deleted only when named with `--branch` together with `--delete-branches --execute`.
- Scripts: the contracts check refuses to run unless given a census base (`--census-base REF`) or told to skip the increase-reason ratchet (`--no-census-base`). The full-suite gate's contracts stage passes the merge base with `refs/remotes/origin/main`, as CI does, and fails if it cannot resolve it. The pre-commit hook skips the ratchet explicitly.
- The 55 Composer tools are listed in `config/cicd/composer-tool-contracts/`, one file per tool, and CI refuses a tool
  that is not in the list. No tool has a tested contract yet: all 55 are open in
  `config/cicd/composer-tool-contract-backlog.yaml`.
- A Composer tool call runs only when its tool was in the list sent with that provider request. A call to any other name, including a name that does not exist, is answered with `error_code: "tool_not_offered"` and the tools offered in that request; it is recorded as an argument error in the new `tool_not_offered` category, changes nothing, and the turn or the planning continues within its existing limits; for the planner, identical refused calls in one answer count once towards them. Its arguments are stored as the marker `tool_not_offered`. The planner code `DISCOVERY_ONLY` is removed. Update saved filters that look for such calls under the status `failed` or that planner code: the record is `arg_error` with that category on both paths.
- Composer plugin hints now carry the tools they depend on. Model and MCP tool results include only the hints whose tools the request offers, as plain text; the catalog API and the `elspeth plugins` commands return every hint as text.
- Knob schemas report defaults in their field's type (a float default authored as `90` is reported as `90.0`).
- **One `.env`, from the start folder.** A command loads only the `.env` of the
  folder it is started in, or the file named with `--env-file`, and prints
  `Environment loaded from <path>` to stderr. The message for a missing
  variable says where to put it. `scripts/skill_rgr/run.py` takes
  `--env-file` and loads no file without it.
- **Read CLI diagnostics from stderr in JSON mode.** Standard output carries
  only the requested JSON document or event stream. Verbose messages,
  `.env` warnings and console telemetry go to stderr, even when the console
  exporter selects stdout. Keep the two streams separate when parsing events.
  With `--format json`, log records on stderr are JSON objects too, one per
  line, as with `--json-logs`. Read stderr by line: an error event has `event`
  and no `level`, and a log record always has `level`. The
  `export_resume_refused` event is now one line, as every other error event.
  Logs of a `--json` report stay text.
- The Composer advisor's hint and checkpoint requests are built as one typed, immutable record with a fixed set of triggers, in place of an untyped argument mapping; ownership of transcripts, reviews and summary parts is checked when the record is built. The provider request is unchanged.
- A Composer tool effect receipt is settled only by the validated settlement path, which writes a settled marker in the same transaction. Readiness reports a receipt as settled only from that marker, and full export verifies it.
- Composer private diagnostic evidence is written only through the typed evidence path and is located by its tool call. A diagnostic-evidence envelope from any other writer is refused with an audit integrity error.
- Readiness refuses a private Composer transcript row that has no call locator.
- Two indexes on lineage frames replace one. Existing stores need the upgrade step in the upgrade notes; a store missing
  only registered indexes is refused with the statements to create them.
- Web UI: message actions, header menus, disclosure toggles and status marks are now drawn as the app's own icons
  instead of text characters, so they look the same on every machine instead of depending on its installed fonts.
- Scripts: the full-suite release gate refuses to run (exit 2) when the venv it tests with was built by a different
  `uv` than the version CI installs. It names both versions and the fix. It also refuses (exit 2) a checkout, log or
  run directory whose path contains `$` or a newline, and a `--root` that does not exist. `--root` is resolved to its
  physical path, with symbolic links resolved, as `realpath` does.
- CI installs `uv` 0.13.8, the version that builds the local test environment, and pins the `uv` binary's SHA-256
  checksum on every `setup-uv` step.
- CI checks that the root `uv.lock` matches `pyproject.toml` before the dependency audit. Only the gateway's lock was
  checked before.
- `elspeth-lints` allowlist governance findings (stale, unused, expired and over-budget entries, including the
  tier-model rule's own) report the allowlist file's path relative to the repository, as every other finding does,
  instead of its absolute path.
- Every SQLite database ELSPETH writes (the audit database, sessions, local accounts, rate limits and database sinks)
  now commits with full synchronous durability, and the sessions database refuses to start if that setting does not
  hold.
- The Azure Container Apps acceptance checks accept only PostgreSQL database URLs, and report an invalid URL by its
  variable name.
- Composer: a targeted plugin-schema read always returns the compact planner contract, and repair feedback no longer
  resends a contract already delivered in the same request.
- A database output refuses only the row that has a field its table has no column for. The recorded reason names the
  fields, and the row follows the output's `on_write_failure`.
- A Dataverse output refuses only the row that cannot be sent, with a recorded reason, and the row follows the output's
  `on_write_failure`: a row whose alternate key is missing, empty or not text, a row without a mapped field, a row with
  an invalid lookup value, and each later row of one write with the same alternate key. The first row with a key is sent.
- **A web run continues after its server was stopped.** The next server of the same build continues it, and until then the run's page
  says that it is running. Finished rows are written to the output before the server ends, unless many are waiting: then the next server
  writes them. A run that was still reading an input that was not kept is ended; its page says why and asks its user to run it again.
  When the server is updated, a run that was in progress cannot continue. If many of its finished rows were still waiting, they are not
  in its output, and a new run does all of its work again. Let long runs end before you update the server.
- A web run that its server stopped and that cannot continue says what its output holds: rows that were already written stay there and a
  new run writes them again, or no rows were written.
- The YAML import accepts a `payload_store` section that holds only `base_path` and `backend: filesystem` and leaves it out,
  because the deployment supplies its own payload folder. A section with any other key or backend is still refused, and the
  refusal names the key.
- Each shipped example names its own payload folder under its `runs/` folder, so the examples run one after another from one
  checkout. `examples/reset.sh` and the launchers delete a database together with its payload folder and its change journal.

### Removed

- Composer: the never-emitted plugin-schema projection-failure and closed provider-discovery responses.

### Fixed

- Composer warns when a CSV delimiter comes from a file and the preview cannot check the columns.
- Composer lets a pipeline run when one source discards every row and another can still deliver rows.
- YAML import names a damaged list in a file comment instead of ignoring it, and asks which prompts are missing.
- The results preview shows JSON Lines summaries saved in a `.json` file.
- Starting a source or sink operation in SQLite no longer scans earlier operations to find the next number.
- SQLite looks up tokens by row instead of scanning the run, regardless of which index was created first.
- Audit export and Web blob checks now close the file or folder and report the original error if the first identity check fails.
- MCP failure reports now count only the last attempt at each step for a token, so a successful retry clears the earlier failure.
- Web recovery reports damaged run statuses even for runs already marked as needing recovery.
- If a folder cannot be listed, the log names it and explains why the storage total is incomplete or cleanup was skipped.
- When `ELSPETH_FINGERPRINT_KEY` is missing, a row address or redirect that needs a fingerprint fails only that row in `web_scrape` and `blob_fetch`.
- Stopping a Dataverse source during a throttle or rate limiter wait now interrupts the run.
- Local outputs wait for a busy file lock and warn after five seconds, then once a minute until the lock is free or the run stops.
- A missed output lease renewal can be retried while the store still considers the lease valid.
- Local outputs can grow beyond 1 GiB while staging and checking the file in bounded parts.
- After a gap of at least 24 hours, automatic recovery starts counting attempts without progress from zero again.
- Replay and verify can read a file that a step used successfully even if a later batch rejected the same file for another row.
- Narrative results identify partial and unavailable previews and keep the summaries they can show.
- Prompt cards use neutral wording when an instruction combines file and inline text.
- Review cards and their headings name the author only when the review establishes who wrote the text.
- YAML import names the step when a prompt needs text or a file.
- YAML import uses the checked draft for review and refuses keys that would merge when saved.
- The import notice lists steps with unnamed missing files even when they also need prompts.
- Saving a prompt file keeps the previous validation result and marks the edit as awaiting a fresh check.
- A new term definition needs a place in the replacement prompt and a fresh review. For plain text, omit the definition.
- To change a structured prompt, edit its parts or replace the whole prompt. Composer refuses a text edit that unchanged parts would overwrite.
- When you attach a file to an unknown query, Composer lists the available queries and leaves the step unchanged.
- Composer checks a term definition before showing its review card. Keep template expressions in the prompt.
- The Composer’s optional prompt-shield recommendation names unchecked prompt fields or the step that changes them.
- The Composer MCP server records calls in the named session’s history before reporting success and keeps that history
  after deletion. Calls without a session use a separate file. If the deletion record cannot be confirmed, the answer
  says the session was deleted.
- Composer sends pasted text as it is, with its indentation and trailing blank lines, in messages, edits and requests about
  a file. The length limit counts what is sent.
- A CSV record with bytes that are not valid in the configured encoding usually costs that row only. The `csv` source and the S3
  source ended there, and the rows after it were missing. The reason names the line and the encoding, and the rejected row
  holds the bytes of the record. An S3 record over `max_record_chars` also costs only itself. With `hz`, `iso2022_*` or
  `utf-7`, CSV, JSON Lines and text sources stop at the first undecodable record because line ends may be lost.
- A run whose source could not be read to its end no longer ends `completed` with exit code 0. With
  `on_validation_failure: discard`, a quote that was never closed, or a header or JSON document that could not be read,
  ended the source without a message. A CSV file read with an encoding that does not fit it could count as an empty file.
  The rows before that place are still written. The run ends `PARTIAL` with exit code 1, or
  `FAILED` with exit code 2 if no row succeeded. The closing line, the JSON events (`sources_cut_short`), the run page and
  the stored error name the source, the reason and the place, and say that the rest was not read. This holds for the
  `csv`, `json`, `text`, `aws_s3` and `azure_blob` sources. After an output write fails, `resume` can finish the rows
  from other sources even if one CSV file was empty or had an unreadable header. See
  [When a source is not read to its end](docs/reference/configuration.md#when-a-source-is-not-read-to-its-end).
- After an output write fails, `resume` can finish rows from other sources even if the `llm` source refused its only answer.
- The `json` source with JSON Lines and the `text` source read a pipe or `/dev/stdin` completely. They lost its rows and the run
  ended without an error.
- A failed run with the audit export enabled exits with code 2, as other failed runs do. It exited with code 4 and named the
  export as the fault. A failed run is not exported, because it can still be resumed.
- With PostgreSQL, a source row whose field names cannot be normalized goes to quarantine or discard and the run continues.
- The CLI now names the output that refused a row and explains why. The failure report counts every failed result once and distinguishes rows omitted by a batch or collector from source validation failures. Outputs record a reason code so changing the message cannot change the report.
- Appending to a CSV file keeps its byte order and works with files that have a UTF-8 mark.
- Appending JSON Lines preserves the file's byte order and accepts a file containing only a byte-order mark.
- CSV, JSON, JSON Lines and text sources, blob expansion and Composer previews consume one matching leading mark when the UTF-16 or UTF-32 byte order is specified.
- In Azure Blob CSV input, a lone carriage return outside quotes ends a record even among other line endings, as it does in local and S3 input.
- CSV output preserves a matching leading mark when appending rows or adding columns with an explicit UTF-16 or UTF-32 byte order.
- CSV append errors for incompatible headers and records now name the output.
- Dataverse queries stop and identify the page if its response omits the `value` array.
- CSV output starts the first appended row on a new line even if the file lacks a final line ending.
  If the file ends inside a quoted cell, the run refuses to append and leaves the file unchanged.
- A Dataverse read without a response body now fails instead of silently dropping rows or treating a record as missing.
- A file stored as JSON Lines is read by line, also under a name such as `orders.json`. If the file shows that the
  `format` in use loses its rows, the call is refused and says what to do. Before, such a run could end without rows.
- The Composer MCP server's record of a `set_pipeline` call keeps the order of the sources and of the branches of a merge,
  as the Web record does. Before, two calls that differ only in that order had the same record.
- "Edit the list" tells the model when its message holds only the beginning of the file, how to read the rest, and to
  save the changed list as a new file. Before, the message did not tell the model that the rest was missing.
- `elspeth resume` makes its first check of a run in the database that the resume itself uses, also when
  `ELSPETH_LANDSCAPE__URL` names it or the settings file writes `LANDSCAPE` in capitals. It read another database then, so
  a run whose payloads were purged was refused later, or a run that can be resumed was refused.
- Composer changes the contents of text files only. For a PDF or an image, it tells the model to create a new
  text file and leaves the upload unchanged.
- The Web run page shows the final status and counts, lists discards by stage and labels recent errors separately.
- Publishing to the shared library stops and names each option in a step, source or output that uses an uploaded file.
  Before, the entry was published without that content.
- The YAML export lists each source, step and output option whose file you need to supply on import.
- A pipeline can be published to the shared library once every open review card is answered, as for a run. The refusal
  names the open reviews.
- The card for a term closes when an edit takes the term out of the prompt.
- A proposal lists every setting that it changes, with the old and the new value, beside Accept and in the chat. Of
  options it says only that they change. The proposal of one node shows its routes and trigger as a whole pipeline does.
- The prompt review of an LLM step with several queries shows which row field stands behind each variable of a query. It
  comes up again when that or `query_input_mode` changes.
- When a step no longer holds what was approved, its review card opens with the present content. Other steps can still be
  edited; the run waits for the answer.
- An LLM step whose model was accepted can take an operator profile in one edit. The model review goes with it.
- The prompt review of every LLM step also names the lookup data, image columns, answer fields and format, and the row
  fields a whole-row prompt can read. It comes up again when one of them changes.
- With reviews on, Composer asks you to approve a changed term definition before the pipeline runs.
- Composer resets keep decisions owed, and Composer restores a parked draft only when its questions and answers match the current draft.
- In a session where you chose "stop asking", a Composer message goes on from
  the reviews the server decides during that message. The message ends with its
  reply, and a proposal it makes can be accepted. A change from another tab is
  refused while the message runs; one saved between sending and starting stays,
  and the message ends in HTTP 409 (`stale_compose_state`).
- After "stop asking", the identity of web requests and an LLM step without a
  prompt shield still wait for your decision, as a prompt read from a file does.
- After you stop reviews, you can still answer open cards. If Composer can't
  load your open decisions, you can try again without starting another run.
- After you stop reviews, a prompt file's card shows which definitions were used
  without your review, and you can approve the prompt.
- The advisor's objection to a pipeline stays with every draft that a message, an
  accepted proposal or an answered review saves after it, also when a message ends
  early.
- When the Composer removes a gate, a web request or an LLM step that has a
  decision for you, the next step of that kind waits for your decision, also in
  a later message and under another name. The same holds when it removes a
  prompt shield that had settled the decision.
- CSV preview reads IDNA files and skips the header check when the sample is too short to decode the column names.
- CSV preview reports when a gate condition returns a result that matches no configured route.
- CSV preview checks the selected arm of a constant conditional even when the other arm reads a field of unknown type.
- Source inspection no longer calls a file binary because the sample ends partway through a character.
- JSON preview lets a later record use a mapped field name from a rejected record.
- A CSV file with a batch step that needs numbers is refused only when no row can get through the pipeline. Before, one
  path to the step was enough, also when no row took it.
- The same holds for a step or output that declares a number for a column that arrives as text.
- A text source over a `.csv` or `.json` file is no longer refused for the columns or records of that file, for example a
  repeated header, and gets no notices about them.
- A `field_mapping` that names no column of the CSV header that the check read is refused before the run. Before, the
  run started and failed.
- A pipeline over a CSV file is no longer refused because its steps and outputs declare more than 256 field types.
- The check of a CSV file reads a quoted first column name after a byte order mark as the run does, and no longer takes
  a column name that it saw only in part for a repeated one.
- A relative `--settings` path reads the file under the directory where you start the command. If a file of the same
  relative path lay beside the installed command or in a folder above it, that file's values were used without a message.
- A run started from the Web keeps the order in which its pipeline declares sources and branches, also after another
  server took it over. It sorted them by name, so a union merge could keep the value of another branch, and the sources
  could be read in another order, without a message. The command line was not affected. See the upgrade notes.
- **Import YAML** lists what a pipeline lacks before it imports it: input files, prompt files and the names of output
  files. It takes many prompt files at once and matches them by name. A query of a step with a common prompt needs an
  answer, its file or the common prompt. An API client gets the same list from
  `POST /api/sessions/{id}/state/yaml/missing-files` and sends `inline_blob_bindings` or the new
  `common_prompt_queries`. Without them the import answers 400 `import_prompt_files_missing`. The export's comment line
  now names the options that held a file. A line without that list names only the step.
  Both the check and the import refuse a line that names a missing step.
- A shared review shows sources and branches in the order in which the pipeline declares them, and an imported copy keeps
  that order. Both had the order of the names, so the copy could compute other values than the original.
- A Composer MCP session file and a long pipeline that the model reads in parts keep the order of sources, branches and
  routes. Both had the order of the names, so the loaded or resubmitted pipeline could compute other values.
- The check of a gate over a CSV file reads the file as its source does, for example with another delimiter.
  It refuses a condition that cannot be evaluated for any row at the gate, even if another branch delivers rows.
  Other evaluation failures on sampled rows produce a warning.
- A text file that contains a link runs without a step that fetches the page. The check of the source refused such a pipeline.
- The closing line of a run that took no row now says `Run EMPTY` as the audit record does, and why: the source discarded
  all it read, or it gave none. The exit code stays 0. In the JSON events only the count `discarded_by_source` is new.
- A row that does not fit what its output declares no longer ends the run. A null, a wrong type, an extra field or a missing
  field costs that row: it goes the `on_write_failure` way of the output, the audit record names the field and the error
  type, and the other rows are written. A message about a row that does not fit a step no longer calls it a schema bug.
- A row that failed at a transform, a gate or a batch counts as failed wherever it ends. If its `on_error` output refused it
  and a fallback took it, the run could end `completed` with exit code 0. The closing line, the JSON events, the web page
  and the MCP reports now count it as failed. The lists of failed rows by step also hold a row that failed at a transform or
  a batch and that its `on_error` output refused. They still leave out a row that failed at a gate.
- A row that lacks one of a source's `guaranteed_fields` no longer ends the run: only that row is rejected, and it goes where
  `on_validation_failure` says. A `text` or `blob_rows` source with a guarantee that no row can meet is refused before the run.
- A row that reaches a step without a field that the step's own `schema` promises (`guaranteed_fields`) no longer ends the
  run. It fails at that step with reason `missing_field` and goes where `on_error` says. If the step declares all the fields
  it can add and cannot supply the missing field, it makes no service call for that row. The same routing applies to a document whose
  header names a column that the `mode: fixed` schema of `blob_csv_expand` does not name (reason `contract_violation`). In an
  aggregation the whole batch goes to `on_error`, as for a value of a wrong type. A collector used to release such a group;
  now the group fails. A step that loses a field it received, or does not write its own, still ends the run; so does an
  aggregation.
- With PostgreSQL and the `psycopg2` driver (an audit database URL that begins with `postgresql://` or `postgresql+psycopg2://`),
  a run no longer fails when one output takes more than 1,000 rows in one write. It ended with exit code 4 before that write
  reached the output, and so did its resume. The `psycopg` driver was not affected.
- An output whose options hold a list or mapping of more than 512 entries, such as a schema that declares every column of a
  wide table, takes its rows. The run ended with exit code 4 at the first write, after every earlier step had run.
- An output whose own options hold a credential, such as a database URL with a password or an Azure connection string, takes
  its rows. So does an output with a column title for a name like `customer_key`. The run ended with exit code 4 at the first write.
- A Web run writes to a database output whose `url` names a secret. It failed at its start, before a row was read.
- A failed query of the disk is no longer taken for "there is no file". An appending text, CSV or JSONL output could replace
  its file without the earlier rows, and `collision_policy` could take a used name for a free one. A JSON source called its
  file missing. The run now ends with the error of the disk.
- A run whose source has an option under a credential-like name, such as a renamed column `customer_key`, can be replayed and
  verified with the same `ELSPETH_FINGERPRINT_KEY`. The replay said that the configuration differs.
- The closing line of `elspeth run` and `elspeth resume`, and their JSON output, count the records that a source discarded.
- A `.json` file with one record per line inside an object is no longer stored on upload, or reported to the model, as JSON Lines.
  A pipeline built on that report lost records.
- A text file over 8 KB is no longer refused on upload with "Detected content type 'application/octet-stream'" when the
  first 8,192 bytes end inside a character, such as an accented letter.
- The model looks up a validation error by its code. By the text of the message it could get the explanation of another error.
- The comparisons that the model reads also report another order of sources or branches, and a change between `1` and `true`.
- A message in a fork of a conversation with a refused plugin option no longer ends with an error; a fork that failed this way can continue.
  The tool rows of a conversation can be listed after such a refusal and in a draft with more than 64 findings.
- A forked session asks for its own reviews of prompts read from files and the terms in those prompts.
- On shared network storage, a file named in row data that shows late fails only
  the row that reads it. Once the file shows, it can be read and stored normally.
  If one row was split into several that read the same file, and only some of
  them found it late, the run is right, but its replay ends with exit code 4
  and reports the difference.
- `elspeth run --execute` names at its start the outputs that keep `elspeth resume` from continuing the run.
- When the prompt guard blocks a request, the message says how to carry on. The blocked message
  keeps its edit button.
- With a prompt guard, a quote or line break in a chat message now counts as one character
  in later turns too. It counted as more there, which could stop every later message.
- A run interrupted by the loss of its server continues when the next server
  has the same installation on another host. The kernel release and the name of
  the host no longer count as a change of the runtime. Another Python version,
  machine type or C library still does.
- An interrupted run no longer stays "running" and blocks its session when the
  next server allows other plugins, has other credentials or rate limits, finds
  a changed secret, or cannot use the saved progress. The run ends with a
  message that says what changed, and what it has written is kept. Run it again.
  The same now holds for a run that was interrupted before its first step, also
  when the telemetry settings that are recorded with a run have changed.
  When such a run fails while it starts again, its audit record ends too, and a
  run that was ended only in its audit record is shown with a message.
- An interrupted run continues by itself when a credential or the fingerprint
  key was missing on the next server and is back. Until then the run waits, the
  server log says so once, and its user can cancel it.
- Resuming a run needs fewer database statements for each row that waits for its
  output: it looks for expired leases by time, no longer before every row.
- A pipeline with a step behind an inner join runs also when the inner branches
  have no step of their own. It passed validation, but its run did not start.
- A run that stopped after an aggregation's result was saved and before its rows
  went on can be resumed when the aggregation is behind a coalesce. The resume
  failed because the rows still named the coalesce that they had left.
- An LLM call that waits for the rate limiter is no longer sent after its
  worker stopped waiting for the row, for example because another worker took
  the row over. The run also ends without waiting for the limiter then.
- A gate after a coalesce can send merged rows on to a step. Such a pipeline
  passed validation, but its run failed at the first merged row; only routes to
  an output worked.
- When the Composer corrected a refused aggregation trigger, it could drop the early flush that you had asked for. The
  correction text now says to keep what you asked for and names the two values that a trigger condition can use.
- The Composer can open and repair an imported pipeline whose aggregation trigger does not fit or whose gate has an empty
  `on_error`. Before, its reply was lost as soon as it read the pipeline.
- An exported pipeline whose queries had their prompts in files can be imported without them. It is saved as a draft that
  names each query without a prompt and cannot run until every one has its prompt. Its review card appears then.
- A step that names its own `model` and has a prompt in every query, without a common `prompt_template`, can be imported,
  and its model gets a review card. The import refused it before.
- **Import YAML** offers a file for a source whose path an export left out.
- The YAML import refuses a whole number beyond ±9007199254740991 and text that is not valid Unicode, and names the field;
  before, the pipeline was saved but could not be opened. Put a long ID in quotes.
- When a store gives a Web run's worker no answer and the run goes on later, the log says `run_worker_ended_early` (a warning,
  without the text of the database statement). It says `run_pipeline_failed` only for a run that has failed.
- While the server reads and scans a large YAML import or a pipeline copied from the library, it answers other requests.
  Before, they waited.
- The YAML import refuses a date or time that does not exist, a number with thousands of digits and nesting beyond the
  64 levels that a run reads, and says so. Before, it ended in a server error.
- Loading an open chat again jumps to its newest message. Before, "Jump to latest" showed for about a second meanwhile.
- With workflow governance, the log says `run_not_continued_for_its_owner` when a run waits because its owner's account is
  not active or its session was archived. Before, nothing said why the run stood still.
- A web run with thousands of LLM calls could finish its work and stay
  `running`; the server then stopped and could not start again (measured at
  6,000 calls, one millisecond from the database). Such a run now ends, and can
  be resumed or recovered. Charging a call no longer gets slower as the run
  gets longer.
- An error while the server recovers one run no longer ends the server or stops
  its start. The run stays as it is and each recovery pass tries it again, the
  other runs are recovered, and the log names the run and the error once
  (`run_recovery_candidate_failed`). A run whose payload folder is away waits
  for the folder, and a cancel that its user asked for takes effect then.
- A web run is continued when the audit database gives no answer for a while, and
  no longer ends as failed. It stays running, also on its page, until the server
  continues it; at most the rows in work are processed again. This holds once its
  whole input is recorded. A run that still reads its input ends as failed, as
  before. A cancel that its user asked for meanwhile takes effect. After a second
  outage within the same recovery interval (300 s by default) the run waits for
  the next periodic pass. A run whose engine seat was taken 20 times without any
  row getting further is still ended, also when each of them ended in an outage.
- A web server goes on when it loses the session lease of a run that it is
  recovering, and recovers that run in a later pass. Before, the server could
  stop. If its recovery task ever ends by itself, the server now logs
  `recovery_task_cancelled` and stops; before, it went on without recovery.
- A file store that does not answer no longer stops recovery or the server
  while it runs. A run whose kept input or output cannot be read at the moment
  waits and continues when the store answers. Other runs go on, and the log
  shows once when a wait begins and once when it ends. With its whole data
  folder away, a server still does not start.
- A web server waits for a session database whose file cannot be read or opened
  for a moment, as it waits for a busy one. A row of one run that cannot be read
  sets only that run aside. A run row without a valid id is counted in the log
  (`run_recovery_rows_without_an_id`) and holds up no other run.
- A web server no longer stops because the session database or the shared folder
  gives no answer for several recovery passes. It logs each failed pass with the
  count, from the fifth on as `periodic_orphan_cleanup_escalating`, and goes on
  when the store is back. A session database that refuses writes, as with a full
  disk, does not stop a running server either: runs that wait for recovery stay
  as they are until it takes writes again, and the log says so once
  (`run_recovery_list_refused`). A server that starts while such runs wait still
  needs a database that takes writes.
- A web server on PostgreSQL no longer stops when the connection to the session
  database ends while it looks for Composer work. It waits and looks again.
- Files that a deleted session left behind hold up nothing else. When one such
  leftover is damaged or cannot be removed, the server starts and runs, cleans up
  after the other sessions and logs that one (`session_archive_leftover_kept`).
  Before, it stopped, and did not start again. Other sessions can be deleted too.
  An entry of that folder that this release does not know is left alone.
- Files of an interrupted upload that do not fit their stored record are left as
  they are, and logged with their session (`session_upload_leftover_kept`). The
  server starts and serves every other session. Before, it did not start.
- An interrupted run whose recorded release or latest checkpoint fails its
  checks is now reported once as a damaged run (`run_recovery_record_damaged`).
  Only its own session waits, and the run continues by itself when the record is
  repaired. Before, every recovery pass tried it again and failed.
- `elspeth abandon` ends a run whose recorded release or latest checkpoint is
  damaged, so that its session can start a new run. When the run's own row is
  damaged, it refuses and names the reason.
- When a session's lease record in the store is damaged while its run works, only that run ends; the server goes on.
- A session that waits for a damaged run says so when a new run or its deletion
  is refused, and points to a new session. A request to stop such a run is
  answered in the same words; it is kept, and takes effect after the repair.
- An interrupted run that could not be resumed because its payload folder was
  away is resumed also when the folder is back before the failure is recorded.
  Before, such a run could end as failed.
- `elspeth run --format json` without `--execute`, or with `--dry-run`, says on stderr that nothing was run and why.
- The `llm` source retries a passing provider error (429, 5xx or a lost
  connection) under the run's `retry` settings, and the audit trail records
  every attempt.
- The LLM gateway guide's derived image installs an adapter with a pinned `uv`
  that the finished image does not keep.
- The JSON source's Composer hint names `snapshot_for_resume` as what lets a
  failed run resume unread rows, for JSON and JSONL alike.
- Two outputs of one run with the same path no longer replace each other's rows. Such settings are refused before the
  run starts, in the CLI and in the Web Composer.
- `elspeth resume` writes each CSV, text and JSON Lines output in its configured
  mode and with its configured collision policy, so the files are those of an
  uninterrupted run.
- `elspeth resume` right after a run or a resume ended, by an error, a stop or a kill, takes back every row that the
  ended process held. It could end with "Cannot complete run" while those rows were still reserved for up to five
  minutes.
- When a worker that joined with `elspeth join` stops on an error in a row, the run goes on. Once that worker has left,
  the first worker processes the row again. The run ends with the error only if the row fails there too. Before, the
  run failed and had to be resumed.
- A follower whose run was taken over by `elspeth resume` says so in one sentence.
- A run that waits for an output write which another worker began now says so once, with the longest time it can take.
- Resuming a run with thousands of rows that wait for an output, and retrying a large output write, no longer takes
  time that grows with the square of the rows.
- An output that receives rows directly and as the `on_write_failure` output of
  another now holds all of them in one file, in every mode. A CSV output adds
  the columns of the diverted rows at the right.
- A resumed run finishes the output writes that were left open before it writes
  new rows to the same output. It no longer waits for its own open write and
  then fails.
- A row that neither an output nor its `on_write_failure` output can write, or
  that lacks a field the latter requires, is discarded and counted as failed.
  A row rejected by its source that does not fit the schema of its output goes
  to the `on_write_failure` output of that output, or is discarded. Such rows no
  longer end the run.
- A row rejected by its source counts as failed and quarantined also when its
  output refuses it, and the `on_write_failure` output takes it or it is
  discarded. A run with rows of the first kind ends `completed_with_failures`
  with exit code 1; it used to end `completed` with exit code 0. A run in which
  the source rejected every row and the output refused them all ends the same
  way, whether the `on_write_failure` output takes them or they are discarded;
  it used to end `failed` with exit code 2. A discarded row stays in the count
  of discarded rows as well. The web run status and the MCP diagnosis count
  these rows alike.
- A run can be replayed and verified when an output refused a row that the
  source had rejected.
- A run that was cut while it recorded discarded rows can be resumed.
- A CSV output with `include_disposition_reason` is written also when the process
  died between a gate's decision and the hand-over of the row, also when the
  resumed run takes the row another way. Every resume of such a run used to
  refuse.
- The reason why an output refused a row is recorded before the row is written to
  the `on_write_failure` output. A run that is cut after that write no longer
  completes without the reason.
- `__diversion_timestamp` in a diverted row is the start of the run in UTC. With
  a SQLite audit database it was off by the machine's own offset from UTC.
- A resumed run replaces the earlier file of a `mode: write` output also when
  that file was changed, removed or put back after the run was cut. It no longer
  refuses, and it no longer reports rows as written when an earlier file with
  the same content was removed. This also holds when the output had refused
  rows that the source rejected before that write.
- An output that could not be reached no longer blocks a run for good. A
  database, Dataverse, local file or audit bundle output that gives no answer
  when ELSPETH checks what it already holds ends the command with exit code 1
  and a message that names the output plugin. Restore access and resume the run.
  This also holds for a first Dataverse lookup that is answered with a redirect,
  400 or a page that is not JSON; the message names the status.
  Before, one failed Dataverse lookup in a running pipeline, or an outage during
  a resume, was recorded as a contradiction and the run could not be finished.
- `elspeth resume` now finishes a run that writes to Dataverse. Before, it
  refused every such run. Rows that Dataverse already holds are not sent again.
  An update of an existing record that Dataverse refused, for example with 401
  or 429, is sent again, and so is one that never left because there was no
  access token, no address or no connection. An update that had no answer or a
  server error stays `UNKNOWN` if the record differs from the row; the message and the
  [runbook](docs/runbooks/sink-effect-recovery.md#finish-the-work-after-unknown)
  say how to finish the work.
- A payload that a run stored and never recorded, as a retried call leaves
  one, is registered when the run ends, so retention removes it with the
  run's other payloads.
- Replay and verify take over the stored payloads of a source run of any size. No time limit ends that step as a whole.
  When it stands still, `purge` may release its hold on the source run after 5 minutes and that of the new run after 10
  minutes. A step that goes on after such a release ends, and the message gives the reason and the command to repeat.
- `purge` also releases the hold on a source run that a replay or verify left behind when its process was ended.
  `purge --dry-run` names how many such holds are due.
- Replay and verify accept a run in which a row was taken up again after an interruption, for example a run that was
  killed and resumed. They repeat the attempts that decided the row, and leave out those that the interruption cut
  off. Each start of a run asks its model services for a short reply before the first row; the reply to the last start
  is the one that is repeated. Earlier releases ended with exit code 4 on such a run and said that the row had no request.
  Known limit: replay and verify can still end with exit code 4 if an interrupted row took another route when the run was
  resumed and went there from one batch, collector or join directly to the next.
- When a repeated row needs an attempt that the recorded run does not have, the error of replay and verify names that
  attempt and the recorded ones. It said that the state of the row was missing or ambiguous.
- Before a replay or verify starts, its stored payloads are checked in pages of 100 and no longer one by one.
- The start of a run checks its payloads and prepares their records before it takes the write lock of the audit database,
  so other writers wait for less time.
- On PostgreSQL, other runs go on writing payloads while a replay or verify records the payloads that it takes over.
  They wait only for the final check of that record.
- When a payload write meets another writer, the one-second limit on checking
  the payload file again starts at the first repeat, so the time of the first
  check does not count against it.
- A run that stores content which `purge` or `reconcile-payloads` is removing
  logs one warning and waits for as long as that command works, then stores
  the content again. It stops only when nothing works on the removal any
  more, and the error names the command to run again and says that
  `elspeth resume` then continues the run.
  The same holds when the command takes a file that no record names while a run is about to use it: the run records
  such a file before it relies on it, and the command leaves a recorded file.
- `purge` leaves content that a start gave up before its run began, or that a closed share held, while a run or
  other holder is live that started before that, because it may have stored the same content and not recorded it
  yet. The first purge after that run has ended removes it.
- The Composer MCP server has about a second less to do when it exits, so a slow or busy machine no longer reaches the
  2 second exit limit in normal use. The limit itself stays, and a server that passes it is still ended.
- The Composer MCP server now has 30 seconds to start instead of 2. One that does not complete its start in that time is
  ended, with one line on stderr that says so.
- One unreadable Composer MCP session file no longer breaks `list_sessions`.
  `load_session` refuses the file and gives the reason.
- A damaged stored Composer operation no longer counts toward
  `composer_async_max_queued_operations`, so it blocks only its own session.
  This holds after a restart and across processes. The worker passes over
  such rows to reach the sound ones, logs each one once per process and reads
  it again every minute in case it was repaired. Each scan still reads past
  them, so remove or repair damaged rows if there are thousands.
- A shared pipeline can be imported while another user's unfinished import is
  damaged. The damaged import stays hidden, is kept as it is and is logged.
- YAML export accepts an imported pipeline whose credential option is exactly
  `${NAME}`, where `NAME` is one of your secrets and may be used there. The
  exported file keeps `${NAME}`.
- A blob preview, a source inspection and the start of a run return or use a stored
  file only after its whole content matches the recorded hash, as a download does.
- One stored Composer operation whose text is not valid UTF-8 no longer stops
  the worker and admission for every other session on SQLite. A lost or
  locked database is still reported as before.
- A session whose stored Composer operation is damaged now says so. Sending,
  reading, stopping and streaming return HTTP 409 with the error type
  `composer_operation_damaged`. Before, sending claimed that a request was in
  progress, and reading or stopping returned a server error. The web page
  stops waiting and offers no retry. You can archive the session.
- When a full replacement gives one name to two components, or repeats a node,
  output or edge ID, the refusal now names the component and the kinds that
  share the name. It reports every clash and unknown edge endpoint at once.
- Verification matches repeated LLM requests to the recorded attempts in
  order. The original request must still match before transport starts.
- Web scrape validates the record source before address resolution or replay
  lookup and preserves the page that caused pagination to stop.
- A payload write no longer ends the run after a short database stall. A
  payload ledger transaction that meets a lock wait, a time limit or a lost
  connection before its commit is repeated in a new transaction (on
  PostgreSQL, a new session) until the operation's 30-second budget (was 10)
  ends. A PostgreSQL server that refuses the new session while it restarts,
  a host that does not answer the connect in time and a host name that does
  not resolve count as such a wait; a refusal that follows the password
  exchange does not. A connect that may not fit in what is left of the budget is not
  started. A failure at the commit itself is decided by
  a confirmation read, as before, and is never repeated. Once a claim has
  committed, its seal or abort has 5 seconds of its own, so a claim that
  succeeded late is still settled. If the web service is stopped while the
  database has been stuck for more than about 30 seconds, the service is
  ended hard and the run continues by takeover or resume. The ledger now waits 5
  seconds for a lock, as other Landscape writes do (was 1), allows a
  statement 6 seconds (was 2) and an idle transaction 10 seconds (was 3).
  These values are provisional. The first wait of a step is logged once as a
  warning, and the error that ends a step whose budget ran out says how long
  and how often it waited, on which database, what is known about the step
  (it saved nothing; it saved nothing but the claim before it is saved; or
  it is not known whether it was saved), and what to check before
  `elspeth resume`. The counters `payload_ledger_phase_waits_total`,
  `payload_ledger_phase_retries_total` and
  `payload_ledger_phase_budget_exhausted_total` report waits by phase and
  reason where a metrics exporter is installed. A purge batch keeps its
  10-second budget.
- A SQLite run no longer ends with `database is locked` after a short stall
  of the Landscape database. Outside a run at work, a write that finds the
  file's write lock held asks for it again for up to the run liveness window (80 seconds), where
  it used to fail after one 5-second wait. Nothing of the write has run
  while it waits, and a writer whose authority ended during the wait is
  still refused by its fence. The first refusal is logged once as a warning
  (a separate JSON log record on stderr with `--format json`),
  and the error at the end of the window says how long the write waited and
  what to check before a resume. The heartbeat of a run, best-effort
  coordination events and the web sign-in audit keep the single 5-second
  wait. These writes are unchanged on PostgreSQL.
- A run that is at work waits for a lock in the Landscape database for as long
  as another writer holds it. This applies to every write on SQLite and to
  payload ledger steps on both databases. The wait is logged as a warning at
  its start and every minute. The time that a payload step itself needs for its
  files and its transactions is not limited either, so large payloads, slow
  storage and a slow database do not end a run. Every other cause of a delay
  keeps its limit, and so do web requests and purge.
- Ctrl-C, a termination signal or a stop of the web server that finds a run in
  such a wait leaves the lock up to 80 seconds more, so that the finished rows
  are written if it is released by then. After that the writes that end the run
  ask once each, for half a second or a little more. A write that waits inside
  a PostgreSQL server follows the same rule. A stop can thus take about a minute
  and a half while another program holds the database. A run whose end could
  not be written stays `running` in its record until it is resumed.
- After an interrupt, the summary shows how many rows the run took.
- A cancel in the Web interface does not end that wait. The run stays at
  "cancelling" until the lock is released; then it decides the row in work,
  writes its finished rows and ends as cancelled. If the web server dies before
  that, if the lock is still held 80 seconds after the server was stopped, or if
  the run loses its session, the next recovery pass records the cancel. As
  before, the finished rows are then not written, and the run's record keeps
  showing the rows it had begun as pending.
- The start of a run, a resume and a join wait in the same way, before the run
  has its record or this process has its place in it. A stop or Ctrl-C ends
  that wait without waiting for the lock. The command says how far the start
  came and exits with code 3. A cancelled web run is recorded as cancelled by
  the next recovery pass. What a stopped start had reserved does not affect
  the next one; the first purge after 10 minutes removes it.
- The page of a run says when the run waits for the audit database because
  another program or run is using it, and since when. While a cancel is
  pending, it says that the cancel takes effect when the database is free. The
  notice appears after five seconds and goes away by itself. On PostgreSQL the
  command line now gives its warning also for a wait inside the server.
- A page that shows a run no longer holds a stop of the web server. With a
  SQLite sessions database the server waited for the run's next event, also
  when the page had been closed, and so for as long as a row was in work.
- The page of a run shows its present state at once, however long the run has
  been going. It was sent every earlier step first, on each connection.
- A run in the Web interface that failed keeps its own error when the session
  database gives no answer at the run's end. The error of that wait used to
  take its place, also in the server log.
- A Composer turn whose session has a damaged lease record no longer makes the
  web server stop itself. That one turn stays as it is stored and is reported
  in the server log; the other sessions go on.
- A web server that is stopped just after the session database gave no answer
  asks once more for the release of a run's lease, and then stops in order. It
  used to end with an error, and the session stayed held for up to 30 seconds.
- A telemetry exporter that fails with an error of its own, not with a failed
  connection, no longer holds the end of a run. A finished run could wait for
  ever if more events were queued. The export now ends for that process, the log
  names the type of the error once and at the end the number of lost events. The
  run keeps its own result.
- A stop that ends a lock wait inside a row gives the row back to the queue,
  and a resume begins it again at once. The attempt that was cut off is
  recorded like that of any row a stop hands back: status `failed` with the
  type `StartedWorkHandedBack`, which is no failure of the row. If the lock is
  still held then, or the process dies, the attempt keeps the status `open`.
  The result of the row comes from its later attempt.
- Both ends of a PostgreSQL connection to the Landscape database notice after
  about a minute that the machine at the other end is gone. Keepalive values in
  the database URL win.
- PostgreSQL connections to the session database use the same keepalives as Landscape.
- A follower no longer leaves its run while a transaction holds the leader's
  seat, and a leader no longer evicts a follower for beats that could not be
  answered while the leader's own were not answered either. A follower that is
  dead is then evicted one 80-second grace period later at the latest.
- A run no longer ends because one heartbeat got no answer from the Landscape
  database. A held lock on an encrypted SQLite database, and on PostgreSQL the
  heartbeat's own 5-second statement limit, a lost connection, a server that
  refuses new sessions, a connect that times out or a host name that does not
  resolve, now count as a busy heartbeat, as other lock waits did. A connect
  times out after the `connect_timeout` of the database URL; without one,
  `psycopg` waits 130 seconds and `psycopg2` as long as the operating system
  does. The run's seat still lapses 80 seconds after its last saved heartbeat,
  and a replaced worker is still refused every write. A broken store still
  ends the run. A refusal that follows the password exchange still ends the
  run.
- Three smaller changes to the heartbeat: a serialization failure, or a session
  that PostgreSQL ended for being idle in a transaction, now counts as busy; a
  statement cancelled by a user ends the run only in the first 5 seconds of the
  heartbeat's transaction, and later counts as the statement limit; and
  SQLite's `database table is locked` during a statement, a conflict inside
  one connection, now ends the run.

- Resolving an interpretation for a plugin with composer hints no longer fails with a server error.
- In an admitted Sessions store, the YAML export action on a refused conversation's banner now opens the YAML view and uses the session name for the file.
- If audit or settlement encounters an unsupported earlier record format in an admitted Sessions store, the turn now returns the earlier-release refusal. The session shows the banner even when the refusal arrives through a running Composer operation.
- Inline file custody now confirms, after it re-reads a settled file, that the composer still holds the session. When another server instance took the session over during that check, custody could report a file the new owner had legitimately changed or removed as an audit integrity failure, or report a file as settled for a request that no longer held the session. It now reports that the session was lost, and the request ends with the ordinary "reload and resubmit" message.
- A quarantined source row holding a value the audit trail cannot store (invalid UTF-8 text, sets, non-text keys, unsupported objects, out-of-range numbers) no longer ends the run. The stored and sink copy holds null in place of that value, and the source quarantine record lists each replaced value's location, type and a bounded description.
- Composer tool calls that complete with a refusal are recorded as failed operations, with their result kept and no revision change; MCP returns them with `isError`. Conversation history shows them as rejected, with guidance.
- Accepting a proposal whose final pipeline write is refused rejects it as `validation_failed` (HTTP 422) instead of failing with a server error.
- MCP prompt-target inspection returns a working revision, so exact substring edits can succeed after inspection.
- `set_metadata` refuses an explicit null description on every path; omit it to keep the description, or pass an empty string to clear it.
- `explain_validation_error` explains every validation code the Composer can emit, looked up by its exact name.
- A `set_pipeline` call with an unknown node type is refused with the node and the accepted node types named.
- A stored Composer operation that cannot be read no longer stops the Composer worker for other sessions. The record is
  left as stored and reported in the log. Its own session accepts no new turn until the record is repaired.
- The Composer no longer advertises a file target for `change_substring` that it could never edit; such calls are refused at admission.
- Accepting a stored proposal for a tool that is never staged for approval is refused and the proposal is rejected, instead of replaying the call.
- The planner is no longer told that a pending proposal made before the session had any saved pipeline can still be accepted once one exists.
- The refusal for a query-template file that would strand pending term reviews stays the same size however many reviews are pending.
- When a row's first Dataverse write finds one existing record with the same alternate key and different values, the sink now updates that record instead of stopping the write as UNKNOWN. Rows sharing an alternate key in different batches of one run are written in order, and the last row's values remain. Rows sharing a key within one batch are still refused before any write.
- YAML export and the Composer MCP server's preview no longer reject a pipeline whose database URL or Power Automate trigger URL is wired as a secret reference. Checks that need the secret's value run on the resolved value before the run starts.
- The Composer can check a Power Automate source whose SAS trigger URL is wired as a secret reference.
- Secret references nested inside a step's options are recognised when the Composer checks those options.
- Runtime validation reports a step placed where its plugin cannot run as `runtime_plugin_placement_invalid`, naming the step, and reports construction failures caused by a step's configuration, a stored secret value or a deployment setting as `runtime_plugin_instantiation_failed`, instead of failing with a server error.
- The validation summary counts skipped checks as skipped rather than passed.
- The database sink's guidance states that web runs accept only PostgreSQL URLs; command-line runs also accept SQLite.
- A row whose inner coalesce lost every branch inside a require_all coalesce now fails only that row, and its enclosing group records the lost branch. When that row was released at the end of input, the run ended in an internal invariant error; it now completes with failures.
- In an admitted Sessions store, accepting a proposal reports a broken internal invariant or unreadable stored data as a server error. Acceptance still returns HTTP 409 if the session moved on, a review card or its prompt file no longer matches, or a record triggers the earlier-release refusal.
- A session's run list no longer fails when one of its saved pipeline versions can no longer be opened; the list reads only each run's version number.
- Forking from, reverting to or attesting a saved pipeline version that cannot be read is refused as an integrity error before anything is recorded, and a repeat of the same request gets the same answer, instead of recording a failed operation.
- A run stopped or interrupted after a nested group failed, before the enclosing member's loss was recorded, can now be
  resumed. Resume rebuilds the failed group from its recorded losses and settles the enclosing member as an
  uninterrupted run would. Collector verdicts are checked against the declared roster on resume.
- Resume and group settlement accept a recorded group loss only when the member's stored lineage matches it, and check
  every member's lineage against the group opener's recorded path. Stored lineage frames are read through one strict
  loader, and the query that skips already-delivered group failures applies the same checks.
- Routes that close a session operation now answer with one error when closing fails in more than one way: the client
  refusal, the original integrity failure, or a server error, instead of a generic server error.
- A fork whose new session was created is reported as created, never as failed, and is no longer undone when a later
  step fails; when the outcome cannot be read, the original error is returned and nothing is undone.
- Run diagnostics keep their recorded model calls when admission is refused; tutorial cleanup counts a rename that was
  written even if the session lease is lost; a failed archive of a half-built import is counted.
- A cancelled fork or import no longer hides the cancellation behind an earlier error; any integrity failure that
  occurs with it is still logged.
- Resuming a run whose pipeline forks into many groups now reads the audit trail in time proportional to the number of
  groups. Restore previously probed every lineage frame in the run for each completed node state, so resume time grew
  with the square of the group count.
- A run whose process ended after a row's final outcome was recorded, but before the row's work item closed, can now be
  resumed. A member's loss is recorded together with its outcome, and resume closes the item with the recorded outcome
  instead of running the row again. Resume previously refused such a run, or failed on a second outcome for the row.
  This adds one database statement per lost collector member and two per lost fork branch, which read the time and mark
  the loss as applied. Rows that complete need no extra statement.
- A run that ended because a transform broke its declared contract on a grouped row can now be resumed; resume
  previously refused it.
- A run that ended on an error while a failed branch was failing its enclosing groups can now be resumed; resume could
  refuse it with "already marked lost". Only losses that were committed before the error are kept, as after a process
  that died at that point. 0.8.20 could not resume some runs stopped at this point either.
- A run that stopped, on an error or a process death, after a row routed to a sink had failed its nested group but
  before that row's work was closed can now be resumed; resume previously ended with "bound-group members that never
  settled", as in 0.8.20.
- A run that ended on an error after a row was split into several rows, but before the new rows were queued, can now be
  resumed; 0.8.20 also refused it. Resume queues the recorded rows once. A transform that returned several rows is
  not called again. For a fork, the gate and any transform before it in the same claim can run again, as after a process
  that died at that point.
- When a run or resume ends with failures or is interrupted, the command line counts the rows whose transform failed
  by step and reason, and lists at most five of them with source position, step and reason in plain words. JSON output
  has the counts in `rows_not_completed_by_reason`, the list in `rows_not_completed` and the total in
  `rows_not_completed_total`. The web run results show the same for discarded
  rows, including a row that a stop ended after an earlier step had run. If a failure record cannot be read, the
  output says so and the command exits 4; an interrupted command keeps exit code 3.
- Resume with many surviving failed groups no longer reads the run's settled groups again for every 64 failures, and
  reads the surviving groups in pages.
- Checking a group's stored lineage reads its descendants in pages instead of loading them all at once.
- Opening a session no longer leaves a stale "Jump to latest" control showing.
- Loading the page or signing in while the server is briefly away no longer signs you out. The page says that the server
  could not be reached and offers "Try again" and "Sign out". Only a sign-in that the server rejects is removed.
- When you sign out and the server cannot confirm it, the sign-in page now says so until you next sign in.
- A page acts with the account it shows. A page takes the browser's latest sign-in when it loads and keeps it, also when
  you sign in to another account in a second tab. Signing out ends the sign-in of that page, and of the other tabs that
  opened with it. A tab whose sign-in has ended returns to the sign-in page at its next request. If the browser still
  holds another account's sign-in after you sign out, the sign-in page names that account and offers to sign it out too.
- When the audit database, sessions database, rate-limit store or local account store fails to start, ELSPETH now closes the database connections and files it had opened before reporting the original error.
- Switching chat sessions opens the new transcript at the right place: an empty one at the top and a loaded one at its latest message, reached without an animated scroll. The jump-to-latest button no longer stays visible or flashes after a switch or when the transcript is cleared.
- Composer: validation repair guidance now describes each fix as an edit to the pipeline proposal, names only tools the planner can use, and states the conditions a repair must meet, so following it no longer leads to a further refusal in the covered cases. A connection named like a pipeline output is now repaired by renaming both its producer and its readers, and a pipeline cycle has its own repair naming the routes that can close it. A step's suggested destinations no longer include its own input. The shared fork-branch message names two barriers and counts the rest.
- Composer: following a validation repair as written now clears its error in more cases. The guidance tells a planner to
  trace a missing field to the step that creates it, to update readers of a nested merge when branches move, to compare
  a numeric gate condition with a value, to use a query's own variable names, and to resend a rejected new component
  instead of patching it. Guidance that a pipeline proposal can receive names a tool outside the planner's palette only
  where it says so, and the LLM step's own option refusals no longer show an edit-tool call.
- `file_inject`: the option help, refusals and documentation now write the null miss policy as `on_miss: "null"`. A bare
  YAML or JSON `null` means unset, which fails the row. The policy itself is unchanged.
- Composer: rebinding a source to another file keeps its configured options when the call omits them and the source
  plugin is unchanged, and the result names the kept options. Options sent with the call replace all of them. When the
  new file differs, `set_source_from_blob` checks the kept options against its header and refuses, naming the settings
  that do not fit (`source_options_file_mismatch`). When the start of the file does not show whether they fit, the
  options stay and the result says they were not checked. A change that waits for approval says so on its card.
- Composer: the repairs for an invalid source, node, output, scope, connection or branch name state the exact length
  limit, characters and reserved names. The repair for two producers of one connection now also names a queue. A coalesce with fewer than two different branches now gets a repair.
- Composer: a pipeline proposal with an unknown node type, a reserved or invalid name, or a name shared between
  components now receives its specific error code and repair.
- Composer: adding, patching or inserting a step whose term review is not wired into the prompt now reports
  `vague_term_unwired`, as a whole-pipeline proposal already did.
- Composer: the planner instructions and tool descriptions now match the tools on review status in edit results, named
  sources, oversized state reads, proposals made before the pipeline changed, model-choice reviews, gate-route
  reviews and files the assistant wrote.
- Scripts: during a merge, the trust-tier ratchet pre-commit hook compares the merged tree against every parent, so a merge is no longer refused for findings a merged branch already carries. A malformed merge record stops the hook without a verdict.
- Scripts: the full-suite release gate quotes the interpreter, checkout and run-directory paths in its stage commands,
  so a checkout whose path holds spaces or shell pattern characters runs every stage with its own interpreter instead
  of failing or matching another checkout's.
- The LLM-audit messages view now shows stored END advisor review passes that made three provider attempts (a
  size resend after two ordinary attempts). The view's accepted values now come from the same definitions the
  pass record and response schema use.
- Composer: the Composer asks the model again, up to twice, when its reply is malformed (a duplicate or already used
  call ID, invalid arguments or an unusable control call), instead of ending the turn at once. This now covers
  ordinary editing turns as well as the planner.
- Composer: a pipeline proposed for approval can be accepted after the turn that proposed it was interrupted.
  Accepting it used to fail with a server error each time.
- Composer: a file named by a pending change is kept until the change is accepted or rejected, whichever tool
  proposed the change.
- Composer: on an escape-hatch turn, a refused admission (a credential in the model's reply, an invalid thinking
  state, or a refused chargeable admission) is reported as that refusal instead of as an exhausted repair budget.
- Composer: persisted tool responses keep the error codes `connection_label_invalid` and `contract_probe_failed` in
  their audit records; both codes are now registered with planner guidance.
- Composer: the plugin-schema tool's description names the keys of both result shapes the planner receives; one
  field kept for server-side bookkeeping is declared untaught.
- The release images now ship the Apache-2.0 licence text of the bundled `tokenizers` 0.22.2 dependency, whose
  installed package carries none, at `/usr/share/doc/elspeth/third-party/tokenizers-0.22.2/LICENSE` (root-owned,
  read-only). A test binds the shipped text to its recorded version and digest, and the release workflow checks the
  text, its owner and mode in the application images.
- A collector's plugin now gets the full lifecycle. A run and a resume call its `on_start`, `runtime_preflight` (when
  the plugin requires it), `on_complete` and `close`, as for any other transform. Previously only `process` was called.
- A process started with `elspeth join` reads payload references as the run's leader does. When the run had refused a
  row's reference and the payload was registered later, the joined process ended with an error. The row now gets its
  recorded row error.
- A run that other workers joined with `elspeth join` no longer fails when one of them takes a row on its way to a
  coalesce or collector that writes straight to a sink.
- Workers that join a run with `elspeth join` now apply `max_expand_group_width` as the first worker does.
- The application and gateway images include a native dependency index and
  bundled notices under `/usr/share/doc/elspeth/compiled`. The index lists
  the installed files, references visible in the binaries and additional
  candidates from the build dependencies. The release workflow checks the
  generated files against the installed wheels in each selected image.
- A run with an `output_mode: passthrough` aggregation no longer fails when its sink discards a row. With
  `on_write_failure: discard`, a row the sink rejected (an encoding or schema refusal, for example) ended the whole run
  with "recovered sink discard outcome is divergent" if a passthrough aggregation had held that row earlier. The row
  is now discarded and counted as failed, the other rows are written, and the run ends `completed_with_failures`. A
  failure sink (`on_write_failure: <sink>`) was not affected. 0.8.20 has the defect.
- A stopped or failed run can be resumed when a row that one aggregation released is held by a later one. Two
  aggregations in a row, the first with `output_mode: passthrough`, left each held row with two acceptance records, and
  resume refused the run with "found duplicate live BUFFERED acceptances" (0.8.20 as well). No row was lost or counted
  twice, but the run could not be resumed. Resume now accepts one acceptance per aggregation, of which at most one is
  without its batch's result receipt. It still refuses two acceptances in one aggregation and two open holds.
- Resume no longer takes the completed batch of an earlier passthrough aggregation for an unreleased result of the
  aggregation that holds the row now ("has divergent completion identity").
- A run stopped while an aggregation holds rows that a row union released can be resumed. Resume refused it with
  "lineage journal/table divergence", because the row union removes the fork frame from the rows it releases.
- A database output stores every field of every row, also when the rows of one write have different fields. A field that
  a row does not have takes the column's default.
- The MCP outcome analysis counts a token as non-terminal only while it has no completed outcome.
  `non_terminal_tokens` counted one for every hold of an aggregation, also for rows that had finished.
- Replay goes on past an address in any valid spelling, for example `?q=a%20b`, `?t=10:30`, `?last`, an upper-case host or
  letters outside ASCII. It asks whether two addresses lead to the same request. The record keeps the address as given;
  it used to write the query anew.
- `web_scrape` follows a next page from a `Link` header with an address such as `?q=a%20b` or `?ids=1,2`. It used to fail
  the row. It also ignores a further parameter such as `title="…"` and a relation that it does not know, as RFC 8288 asks.
- A redirect that names more than one target fails its row. So does an answer of Document Intelligence or Content
  Understanding whose `Operation-Location` names more than one address. A fragment in that address is not used.
- When Content Safety or Prompt Shield answers with a redirect, the reason of the row is now the status and "redirects
  are not followed". For another error answer of these two, and for a network error of an Azure or Dataverse request, an
  address in the error text has the same form as in the record of the call.
- The record of a Dataverse call has a fixed marker in place of a response header value that is not ASCII, like the
  record of each other HTTP call. The addresses in `Operation-Location` and `Azure-AsyncOperation` headers have the same
  form in the record as those in `Location`, except that a control character in them stays as received.
- The record has a fixed marker in place of an address if a control character makes it unclear where a part of the
  address begins or ends. This holds for the address of a request, for each address that a redirect leads to and for
  address headers. An address header that names more than one address gets the same marker.
- A replay ends with exit code 4 when a recorded answer cannot be reproduced exactly, although the recorded run
  succeeded. Examples are an address header that names two addresses, or one with a space that is not encoded or a
  fragment that is not ASCII. A redirect that was refused for such a header is repeated.
- A redirect to something that is not a web address, such as `mailto:`, fails only its row. So does an address that
  cannot be requested, for example because it is too long. A redirect to an invalid port or IPv6 address is not tried
  again.
- A database output needs INSERT and not SELECT on its target table, also when it inserts a single row.
- Rows that an output receives from `on_validation_failure` or from a transform's `on_error` are written together,
  whatever their error messages are. Each row keeps its own error reference in the audit trail, and within one route the
  rows are in source order. Rows that reach one output by different routes are written route by route.
- The number of rows in one write of an output is not limited by the size of the write's audit record. Each accepted and
  each refused row is recorded.
- A write of many rows to one output reserves its rows in pages of 100, with a fixed number of database statements per page.
- A run can be resumed after one or more of its resumes were cut while they held rows rejected at the source, once the
  item leases of the cut resume have expired. Each waiting row is written once and keeps its own error reference. The
  first resume of a run with such rows also finishes when its source sets `snapshot_for_resume` and the run was cut
  while it still read that source. Resume accepts the failed source state of a row only when the row's own record says
  that the source rejected it and the error, its hash and the routing decision agree. Any other disagreement stops the
  resume.
- On SQLite stores, the Web API now gives the times of run outputs, run diagnostics, the audit story and Composer
  preferences with their zone (UTC). They came without one, so a browser outside UTC showed the time of an output, or
  the start of a run in the audit story, wrong by its own offset.
- When a run starts again before its first step, the start event carries the stored start time in UTC. On SQLite stores
  the Datadog exporter placed that event wrong by the machine's offset from UTC.
- `PATCH /api/composer-preferences` stores a time that a client sends with an offset as the right instant on SQLite too.
  A time without a zone is refused.
- Replay and verify go on past a row that failed before it sent a request, for example because its host name did not
  resolve. This holds for `web_scrape` (also for a later page of a paginated row), `blob_fetch` and `azure_ai_search`,
  and for Azure rows without a managed identity token. Replay gives the row its recorded failure without a lookup.
  Verify looks the name up as it does for any other row, and reports a mismatch at the end of the run, after all rows,
  if the row could now send its request or fails for another reason. A row with neither a request nor such a failure
  on record still stops the run, and so does a row whose recorded pages do not agree with its recorded calls. For
  these Azure failures the recorded reason has `error_type: RetrievalNotSentError` and a fixed code in `cause`, such
  as `blocked_range` or `token_unavailable`; the text stays in `error`.
- Replay repeats the failure of a `web_scrape` or `blob_fetch` row that failed while it followed a redirect: the target
  was refused or did not resolve, the connection failed, or there were too many redirects. The recorded call error has
  the kind of refusal in `url_refusal`, and the recorded call keeps every redirect. Verify follows the redirect again; it
  stops the run if the refused target is allowed now or a target does not resolve now.
- Replay and verify stop a `web_scrape` row that reached `pagination.max_elapsed_seconds` at the page where the source
  run stopped it, and never by their own clock. The recorded reason of a pagination limit names it in `cause`:
  `elapsed_time`, `body_size` or `output_size`.
- Replay goes on past a row whose response body was refused while it was read, for example because it was larger than
  `max_body_bytes`, and gives the row the same failure. The recorded call error has the number of bytes in
  `refused_body_size` and an exceeded size limit in `body_limit`; replay needs both. If a redirect led to the refused
  body, the call records the first redirect and each hop instead of the refused response.
- Replay and verify of a run with a row that ended with `retry_timeout` or `poll_timeout` could stop, or record another
  reason. They now end the row where the source run ended it, from the recorded calls and the recorded reason, and
  never by their own clock. This holds for the Azure safety, Document Intelligence and Content Understanding
  transforms, the Bedrock guardrails, `llm` with several queries and `aws_textract_document_analysis`. If the calls
  and the reason do not agree, the run stops.
- Replay and verify stopped with exit code 4 at an `llm` row with several queries whose retry time ran out after a
  rejected answer. They now end that row with the recorded reason.
- Replay and verify stopped with exit code 4 at a row whose search pattern (`azure_ai_search`) or prompt template (also
  `llm`) took too long, or whose template worker was lost, in the source run. They now repeat the recorded failure, and
  no longer apply the time limit of the search pattern to a row that met it.
- Replay and verify stop if the source run published the payloads of a call that it no longer records.
- A continued run finishes a row that takes another route than it took before the interruption and reaches, behind a
  batch, a step it had already begun. Such a run ended with a database integrity error, and in the Web it stayed
  failed. From then on each later claim of a row whose work was interrupted numbers its transform and gate attempts
  above every attempt recorded for the row, so the highest attempt at such a step is the one that stands. A row that
  was never interrupted keeps its numbers and costs no further read.
- A CSV sink with `include_error_reason` or `include_disposition_reason` writes a row whose error text the credential
  check withholds, with `<redacted-secret>` in place of the text, and the run continues.
- Three displays read a row correctly that was processed more than once at a step, after a retry or when an interrupted
  run was continued. The tree of `elspeth explain` shows the row and its outcome; it was missing there, and it now
  stands under the steps of the attempt that counts, also when that attempt took another way or ended earlier. The Web's
  discard summary counts a row that a gate error discarded once, at that gate; it could count the row at two gates. A
  failed run's message and event no longer name a step whose failed attempt the same row later replaced.
- The report of an interrupted run, and `elspeth resume` without `--execute`, say that a run with an output that
  `elspeth resume` refuses (a JSON array, a document, S3 or Azure Blob Storage) cannot be resumed. They offered the
  resume, and `elspeth resume --execute` then refused it.
- The dry runs of `elspeth resume` and `elspeth abandon`, and the hint that a follower prints when its leader is gone,
  say for a running run that a web server started what `elspeth resume --execute` does: it refuses the run, because a
  web server continues it by itself. They name the way to take it over: `elspeth abandon --execute`, then `elspeth
  resume --execute`. They recommended the resume alone.
- The numbers in the closing line of a run add up. Rows that an output refused and that went to its fallback output were
  in none of them; they are now named as `sent to a fallback output`. The line says that the quarantined rows are a part
  of the failed ones, and when a pipeline split or combined rows it says that the counts are results. `elspeth resume`
  names the quarantined rows and those sent to a fallback at its end. JSON output has the new fields `sent_to_fallback`
  and `rows_split_or_combined` (`run_completed`), and `rows_sent_to_fallback` (`progress`, and with `rows_quarantined`
  the result of `resume`); the other fields are unchanged.
- A stop signal is taken at every moment of a run. A signal that arrived in the instant in which the run itself was
  waiting on its stop signal, or a second signal in the instant of the first, could leave the process unable to answer
  any signal: the run stayed `running` until the process was killed. No row was lost by it.
- An import refuses, with status 400 and the name of the component, a pipeline decision review whose term is not
  registered, and a review block on a sink. Such a pipeline was saved, and the session then refused to load or to
  change it.
- A gate, web request identity or prompt shield decision stays on its own kind of step: a Composer change that makes
  another kind of step out of that one is taken only without the decision's `interpretation_requirements` entry.
- An upload whose file name holds a NUL character is refused with the answer for an invalid file name. It ended as a
  server error.
- `elspeth-composer` names the extras it needs, `mcp` and `webui`, when one of them is not installed. The guide named
  `mcp` alone, and the command then ended with an import error.
- `examples/reset.sh` also clears the run folders of examples that have one folder for each variant (`runs_<variant>`).
- The Key Vault example loads and runs from the repository root. Its settings named no schema and no rule for invalid
  rows.
- A CSV sink in append mode finds the header of an existing file below blank lines, as the CSV source does. It took the
  blank line for the header. A file that holds only blank lines gets a header.
- The speed of a long run no longer depends on the order in which its audit store happened to create its indexes.
  That order differed from store to store. In some stores, and in others with SQLite 3.40, sealing a page of payloads,
  releasing a group, writing a page to a sink or recovering an expired lease read the whole run, so the time grew with
  the square of the rows. A store now creates its indexes in one fixed order, and these reads and writes find their
  rows by the narrow index in any order.
- `elspeth resume` says which appending output cannot be read, and why, when the existing file has another encoding,
  has no readable CSV header or cannot be opened, or when its database gives no answer. It ended with a Python traceback.
- When a database was reached but answered the check of an interrupted output with an error, or has no such table, the
  message says so. It said that the database could not be reached.
- `elspeth --managed purge` names a payload file that is a link, a folder or has a second link, and says what to repair.
  It ended with a Python traceback.
- The Azure OpenAI example and the pooled settings of both Azure sentiment examples load. They named no field that the
  prompt reads, and the pooled ones no place for a row whose call failed.

### Known limits

- If a run is cut after an output has planned a write and before the rows it
  refused are recorded, the resumed run records the hash of each reason instead
  of its text. This also holds when the output had not written anything yet.
- A Web run that waits shows as "running", and its page does not say why. It
  waits when the audit database or the file store gives no answer, when a
  credential, a key or its stored files are missing, when its user's account is
  inactive, or when a write to another system may or may not have happened. The
  server log names the run. `run_recovery_deferred` gives the `cause` of a run
  that the server tries again by itself.
  `run_pipeline_recovery_required` names a run that stays until its user cancels
  it; the reason is in the column `recovery_required_reason` of the table `runs`
  in the session database. An inactive account can leave no log line, so check
  the account as well.
- A model call that is open when its run is stopped can be missing from the audit
  record. The provider may still have processed and charged it.
- If shared storage fails briefly while a run reads its input file, the run ends
  as failed and must be started again. `snapshot_for_resume: true` does not
  change this. With it, a CSV or JSON source, if it is the only source of the
  run, reads and keeps its whole input (up to 64 MiB) before the first row is
  processed. If a command line run fails or is interrupted after that,
  `elspeth resume` can also process the rows that were still to come.
- `elspeth resume` refuses a run that writes to a JSON array, a document, S3 or
  Azure Blob Storage. `elspeth run` says so at its start, but not for a run that
  it starts through `depends_on`. Web runs are not affected.
- With a prompt guard, a pipeline that holds one text of about 10,000 characters
  or more blocks the chat of its session. Keep long prompts in files.

### Dependencies

- `web_scrape` replaces html2text with markdownify and adds lxml. The
  release image builds lxml against Debian's shared XML libraries.
  CI checks the installed application and gateway dependencies against
  `config/cicd/dependency_licences.yaml` and still produces both reports.
- filelock moves to 4.3.3 in the application and gateway locks, for published advisories. A `filelock>=4.3.0` floor in the application's dependency constraints keeps earlier releases out of its lock.
- The gateway image requires sqlite-libs 3.54.1-r0 or later, for published advisories in the version its pinned base image ships.
- The release image's runtime base moves to the current distroless Debian 13 image, which carries the fixed C library (libc6 2.41-12+deb13u6) for a published advisory.
- The frontend's vite development dependency moves to 6.4.6, for a published advisory. The release image is unaffected: it carries only the built frontend, not the development server.

### Publication and acceptance

Automatic image publication from main remains held. The 0.8.21 tag and
container publication follow successful required checks and the protected
merge. Operator signing, live-provider acceptance and deployment remain
separate steps.

## 0.8.20 - 2026-12-01

The Web Composer's per-row input cost estimate on LLM nodes, added in
0.8.19, is removed, and the `/validate` response no longer carries
`known_costs`. Validating a pipeline with inline LLM prompts is served from
the validation cache again, and the first validate in a process no longer
loads tokenizer files. Web server recovery honours a user's cancel, a stop
ends a run `interrupted` only when it kept the run from recorded work, a
stopped resume writes the rows it had already decided, and a merge fired by a
lost branch reaches its sink. The session epoch stays at 79
and the Landscape epoch at 51, so 0.8.19 session and Landscape stores open
unchanged. Resuming a run across a release is not supported, so finish or
abandon interrupted runs before upgrading; see the upgrade notes. The dated
entry does not establish qualification, a published tag or an image.

### Upgrade notes

- **No schema epoch change.** The session epoch stays at 79 and the Landscape
  epoch at 51, and no table, column or CHECK changes, so 0.8.19 session and
  Landscape stores open unchanged. This authorizes no migration, reset,
  restamping or downgrade.
- **Upgrading from 0.8.18 or earlier: apply the 0.8.19 and 0.8.18 upgrade
  notes first.**
- **Finish or abandon interrupted runs before upgrading.** Resuming a run
  across a release is not supported. After this upgrade every interrupted web
  run is refused, and so is a CLI run with an LLM step (this release changes
  the LLM transform's source again) or with a config gate, coalesce, queue or
  row union (these record the ELSPETH version).
- **Run `elspeth join` followers on the same release as their leader.** A
  CLI settings file with `llm_profiles` now resolves to a different settings
  hash, so a follower on an earlier release is refused with `join_refused`.
- **Breaking: the `/validate` response no longer carries `known_costs`.** A
  client that reads the field must stop. There is no compatibility response.
- **`tiktoken` is no longer a direct requirement.** The `llm`, `webui` and
  `all` extras no longer declare it. It stays installed as a LiteLLM
  dependency, and no locked version changes.
- **A run fails with `AuditIntegrityError` when the recorded losses of an
  aggregation group that has no verdict yet contradict the group's record.**
  This applies to losses recorded at an aggregation (collector) group: when
  such a loss names a group that has no group record, or the group has more
  lost members than members. It is checked when a resume decides what work is
  left and restores its aggregation groups, and when a stop decides whether a
  run still owes work.

### Removed

- Web Composer: the graph view's node card for an LLM node no longer shows
  the known uncached input cost per row, and the `/validate` response no
  longer carries `known_costs`.

### Changed

- Web Composer: validating a pipeline whose LLM prompts are written inline is
  served from the validation cache again, so a change to the pipeline no
  longer runs one more full validation than needed. Secret references and
  prompt-file bindings still skip the cache.
- The first validate in each web server process no longer loads tokenizer
  files, which took about 0.2 s.

### Fixed

- An operator LLM profile can set `pool_size` to bound concurrent provider
  calls for each profile-bound LLM transform; ordered queries remain sequential.
  Concurrency applies to the queries within one row. On the web, a pooled
  multi-query transform keeps the one-hour capacity-retry budget instead of
  the 30-second bound for sequential ones.
- Web server recovery honours a user's cancel. When recovery resumes a web
  run that is pending or running and already carries a cancel, the run ends
  cancelled by the user instead of being held for recovery. This includes a
  cancel that arrives while recovery is still deciding. Recovery refuses to
  resume a run that has already ended.
- A `best_effort` coalesce that writes directly to a sink no longer fails the
  run when the merge is fired by the loss of its last branch: the merged row
  reaches the sink, as it does when an arriving branch fires the merge. Such
  a run could not be resumed either.
- A stop ends a run `interrupted` only when the run recorded work the stop
  kept it from doing. A stop that comes after all work is done ends the run
  with the status its work produced. A run whose interrupted status cannot
  be established ends `failed`, a status a resume accepts; it never ends
  `completed`.
- A resume that is stopped after its preflights writes the rows that were
  already decided and waiting for a sink before the stop, and starts no
  further work. The next resume writes everything else, and each row is
  written exactly once across the resumes. A stop that is already set when
  the resume starts writes nothing.
- A group loss that the run applied in memory is recorded as adopted in the
  same commit as the work that caused it, and a resume reads it from the
  record instead of replaying it. No column or name changes.
- `rows_coalesced` includes merges fired by a timeout or end of input at a
  terminal coalesce.
- On SQLite, the web sessions database clock keeps millisecond precision.
  LLM call times in the audit trail were anchored to a whole-second clock
  and could be recorded up to one second early. PostgreSQL is unchanged.

### Known issues

- A `require_all` coalesce that writes straight to a sink, and is not itself
  inside another fork's branch, ends its run as failed instead of completed
  with failures when one branch's row error is routed to a sink; the failed
  row is still written to that sink and nothing is merged. Workaround
  (measured): route that branch's row errors to discard instead; the failed
  row is then not written anywhere. Inside another fork's branch the same
  case ends completed with failures. (Present since at least 0.8.16; fix
  planned for 0.8.21.)
- A web run whose run record ends at the moment a resume is deciding about
  it can be left marked as needing recovery, although its run record shows
  it ended; recovery does not settle it. (Present before this release.)

### Publication and acceptance

Automatic image publication from main remains held. The 0.8.20 tag and
container publication follow successful required checks and the protected
merge. Operator signing, live-provider acceptance and deployment remain
separate steps.

## 0.8.19 - 2026-11-30

Web server recovery that settles stuck runs with a reason, a known per-row
input cost on LLM nodes, prompt-guard checks that carry the check's prompt in
every call, exact reading of large numbers in stored canonical JSON, accurate
sink-effect and collector audit records, and engine and web fixes for queued,
failed and interrupted runs. The session epoch stays at 79 and the Landscape
epoch at 51, so 0.8.18 session and Landscape stores open unchanged. Resuming a
run across a release is not supported, so finish or abandon interrupted runs
before upgrading; see the upgrade notes. The dated entry does not establish
qualification, a published tag or an image.

### Upgrade notes

- **No schema epoch change.** The session epoch stays at 79 and the Landscape
  epoch at 51, and no table, column or CHECK changes, so 0.8.18 session and
  Landscape stores open unchanged. This authorizes no migration, reset,
  restamping or downgrade.
- **Upgrading from 0.8.17 or earlier: apply the 0.8.18 and 0.8.17 upgrade
  notes first.**
- **Finish or abandon interrupted runs before upgrading.** Resuming a run
  across a release is not supported. After this upgrade every interrupted web
  run is refused, and so is a CLI run with an LLM step (this release changes
  the LLM transform's source) or with a config gate, coalesce, queue or row
  union (these record the ELSPETH version).
- **Runs stopped by the system now end `cancelled` with a reason.** A run that
  web server recovery settles ends with status `cancelled`, cancellation
  source `reconciler` and `settlement: stopped_by_system`, with the reason in
  `error`. Before, such a run stayed `running` and held its session until the
  user cancelled it, or was cancelled without a message. Anything that reads
  `cancelled` as a user's decision should check `cancellation_source` or
  `settlement`.
- **Runs already marked as needing recovery before the upgrade are not
  settled automatically.** They stay held until the user cancels them, which
  now frees the session in the same pass. The fix settles runs that get stuck
  after the upgrade.
- **A run interrupted while reading its input is settled even if its owner
  can no longer start runs.** If the owner was disabled (or otherwise refused
  at run start) before recovery, the run ends `cancelled` with the
  interrupted-read message and its output files are kept as found. Before, it
  ended `failed` as a refused run start, with its outputs marked failed, or
  stayed held for recovery when workflow governance is on.
- **A run that fails while it is being abandoned stays failed.** If a run
  fails at the same moment it is being abandoned, it now stays failed instead
  of being marked as interrupted; `elspeth abandon` reports that the run is no
  longer running.
- **Some interrupted runs are still cancelled without a message:** a run that
  was shut down cleanly with all its input read (on the same or a changed
  build), a run abandoned with `elspeth abandon`, and a run whose settlement
  is interrupted by a second failure before it commits.
- **Changed:** prompt-guard audit records are version 3: the version 2 fields
  plus `calls_planned`, `calls_sent`, `calls_reused`, `calls_retried`,
  `window_units` and `window_characters`. Stored records are not rewritten.
- **Changed:** a custom `PromptGuardClient` subclass must implement
  `plan_calls`, `inspect_call` and `request_context`; a subclass missing any
  of them fails when it is created. A malformed composer prompt-guard setting
  now names the Azure settings type in its error message; configuration keys
  are unchanged.
- **Changed:** when a run fails, `elspeth run` takes its outcome and routing
  counts from the audit trail recorded after the run was marked failed. If
  that summary cannot be read, the counts are reported as unknown, never as 0,
  and JSON `run_completed` events carry `outcome_counts_known`.
- **Changed:** new refused-result `response_lost` rows carry two extra keys in
  their evidence, `cause` and `refusal_type`; an external tool that parses
  that JSON strictly must accept them. Existing `response_lost` rows and their
  hashes are unchanged, and no attempt state changes.
- **Changed:** the database sink builds its result inside its write
  transaction, so a write whose result exceeds the evidence bound now fails
  and rolls back, where it previously committed rows the run could not then
  record.
- **Changed:** the TUI node detail, web run diagnostics and MCP
  `get_node_states`/`get_errors` now show a stored very large number (2**53 or
  more) in float notation, for example 1.152921504606847e+18, instead of
  integer digits.
- **Changed:** call verification refuses a recorded difference holding a
  number too large for a double (for example 1e999) when it is recorded, with
  the same error as before, instead of later. A stored verification row whose
  integer exceeds the decoder's digit limit is now reported as an
  audit-integrity error.
- **Changed:** CSV audit-export bundles that hold a very large number (2**53
  or more) now verify. A bundle frame holding a large integer that is not a
  double's canonical spelling is refused with "verified data chunk contains
  invalid JSON" (previously "verified data records must be exact canonical
  JSON objects"); the error type is unchanged.
- **Changed:** MCP `list_collisions` fingerprints a legacy collision value
  holding a very large number canonically. No release since 0.8.16 writes
  such rows.
- **Changed:** the package now declares `click`, `rich` and `soupsieve` as
  direct dependencies, and the `webui` extra declares `starlette`. The `llm`,
  `webui` and `all` extras declare `tiktoken`, which the LLM node's offline
  token counts import directly. No locked version changes. An unlocked install no longer depends on other packages to
  bring them in; before, a newer `typer` could leave `elspeth` unable to
  import its replay and verify commands.
- **Changed:** rows sent to `azure_content_understanding` whose result has
  `contents: null` or an invalid content `kind` go to the transform's
  `on_error` as `malformed_response` and are not retried. They were successful
  rows with empty markdown or a page count of zero. Results with
  `markdown: null` are unchanged (empty markdown).
- **Changed:** in the Web Composer, validating a pipeline whose LLM prompts
  are written inline, not held in prompt files, is not served from the
  validation cache, so each change to the pipeline runs one more full
  validation than before. On the test host that adds about 1.4 s per change
  for a pipeline of 25 LLM nodes with 3 queries each, and about 0.16 s for 4
  LLM nodes with 2 queries each. Pipelines whose prompts are held in prompt
  files are not affected.
- **Changed:** the first validate in each web server process loads the
  bundled tokenizer files once. On the test host that first validate took
  about 0.8 s longer than before.

### Added

- Web Composer: the graph view's node card for an LLM node shows the known
  uncached input cost per row. It counts each call's static prompt text with
  the tokenizer files bundled with LiteLLM and prices each call. It is a
  display, never a run total, budget or exact charge: when a prompt injects
  row data the figure is a floor ("At least"), and a model with no catalogue
  price shows the figure as unavailable. The figures never reach the planner.
- Web API: run responses (`RunResponse`, `RunStatusResponse`) have a new
  optional `settlement` field. The value `stopped_by_system` means recovery
  ended the run, and `error` gives the reason. The web UI shows that reason in
  the run outcome notice and the run history. The field is absent (`null`) for
  every other run.

### Changed

- Web Composer prompt guard: every call in a check carries the check's
  prompt, and already-allowed text of the same request is checked again with
  it, within a bounded window. A transport error, HTTP 429 or HTTP 5xx gets one
  retry inside the check deadline. Prompt-guard adapters now plan and run their
  own calls; the Azure adapter keeps its limits, request bytes, headers and
  decisions.
- Pricing: a model name is not looked up when the pricing library would sign
  in to the provider or query the provider's server to price it. Its node
  shows token counts with no price, and runtime cost recovery reports the cost
  as unavailable. A name the library signs in for is also never resolved for
  a routing question. Catalogued Ollama and Lemonade names, which previously
  showed $0.00, now show token counts with no price.

### Fixed

- Web server recovery: a run left stuck after its process was killed, or after
  the server was upgraded while it ran, is now settled by the next recovery
  pass instead of staying `running` and holding its session. The run ends
  `cancelled` with a message saying why, and the session can start its next
  run without the user cancelling it first.
- Web server recovery: a run stopped while it was still reading its input now
  ends `cancelled` with "This run was interrupted while reading its input; run
  it again." instead of being cancelled without a message.
- Web server recovery: a run that cannot continue because ELSPETH was updated
  while it was in progress ends `cancelled` with "ELSPETH was updated while
  this run was in progress, and the run cannot continue on the new version;
  run it again.", and a run whose runtime environment changed ends with "The
  runtime environment changed while this run was in progress, and the run
  cannot continue; run it again."
- Web server: cancelling a run that is held for recovery now ends it in the
  same recovery pass and frees the session. A user cancel made while recovery
  is settling the same run takes precedence over the settlement.
- Web server recovery: a cancelled run whose closing steps did not finish
  because of a crash, including one left that way by an earlier release, is
  closed by the next recovery pass.
- Web server recovery: a completed run whose final event cannot be recorded
  consistently is no longer retried on every pass. After 15 minutes it is
  marked for operator attention and an error is logged; its outcome stays
  `completed` and it does not block the session.
- Web server recovery: a refused run start whose run is taken over or revived
  by another process at the same moment is left for the next recovery pass,
  instead of being marked as needing recovery for a compatibility mismatch.
- Web server recovery: one run's failure no longer ends a recovery pass. The
  pass visits every run, logs each failure with its run id, and then raises
  the first failure that retrying cannot fix (anything other than a transient
  database or worker-admission error), or the first failure if every one is
  transient. At startup, every run is tried before the server refuses to
  start.
- `elspeth abandon` no longer marks a run interrupted when the run failed or
  completed after the command checked it; the command now refuses that run,
  and its own outcome stands.
- Web: a run waiting for the execution worker shows "Queued — waiting to
  start" instead of "Running", and Execute stays disabled while it waits,
  including after the page is reloaded.
- Web server: background owner loops (the archive sweep, the composer worker,
  the loss watcher and the instance heartbeat) treat a refused worker-pool
  admission as a bounded, retried failure instead of stopping.
- Web Composer prompt guard: a check whose calls end without a decision is
  recorded as unavailable (`service_error`), the request is refused, and no
  text is admitted for reuse.
- A failed run no longer reports every processed row as succeeded when its
  output was refused or rolled back.
- Engine: a collector flush that quarantined some members now completes the
  run with failures (CLI "Run PARTIAL", exit 1) instead of failing the run's
  end-of-run counter check.
- Engine: a collector flush records the plugin's success reason and context in
  the audit trail before any rows are released. A reason or context the audit
  trail cannot record fails the flush like a plugin exception, and the group's
  members stay held for the next attempt.
- Resume: a run whose process died after a collector arrival was adopted but
  before its hold opened now resumes; it was refused with "No entry in
  state_ids". An arrival whose group had already adopted a member loss is
  still refused at resume, and so is a row that a nested collector released
  into the collector around it.
- Sink effects: when a sink's write has happened but the result it returned
  cannot be recorded, the attempt is now recorded as `response_lost`, with the
  cause `result_refused` and the refusing error's type name (from a closed
  set, never the message), so the next resume reconciles it. A lost answer
  still records exactly the bytes it did before.
- Sink effects: a sink's commit or reconcile result is checked against the
  audit record's evidence rules (the 64 KiB bound and the credential-material
  scan) when it is built, so a result that builds can always be recorded.
  Other sinks than the database sink refuse at the same point as before, with
  a clearer message.
- Audit records holding an integral number of 2**53 or more now read back
  exactly as written (the returned-attempt record, member lineage, the signed
  audit-export manifest check and the final-manifest verifier, which also
  checks its input is canonical).
- Reading canonical JSON refuses an integer literal beyond the safe range
  unless it is exactly a double's canonical form, instead of rounding it.
  ELSPETH never writes such a literal, so only altered or corrupted records
  are affected.
- Web Composer planner: a tool schema holding an integral number of 2**53 or
  more no longer stops the request. No shipped tool has one.
- `web_scrape`: a CSS selector that the selector library parses but cannot
  match, such as a pseudo-element (`p::before`) or an at-rule (`@page`), is
  refused as an unsupported CSS selector when the configuration is validated.
  Web validation now reports it as a failed plugin check instead of failing
  with a server error.
- Azure Content Understanding: a completed analysis whose `contents` is null,
  or whose content item has a missing, null, non-string or unknown `kind`
  (only `document` and `audioVisual`, exact case), fails the row as
  `malformed_response` instead of producing a successful row with empty output
  or a page count of zero. The error names the type or a fixed reason, never
  the returned value.
- Web Composer: an approval request that fails pipeline validation now
  returns the same 422 response as the execute route, including its `kind`
  field.
- Web Composer: when a provider rejects a request as too large but its client
  library reports a rate limit or bad request, the recorded provider status is
  now the provider's 413.
- Release publishing: the image smoke test no longer fails when the image user
  and the CI runner are different users, so a tag publish can complete.

### Publication and acceptance

Automatic image publication from main remains held. The 0.8.19 tag and
container publication follow successful required checks and the protected
merge. Operator signing, live-provider acceptance and deployment remain
separate steps.

## 0.8.18 - 2026-11-26

Canonical form v2 for new runs, worker coordination and recovery fixes in the
engine and the web server, a credential check on prompt files and each model
message, Web Composer request-size and validation fixes, a release image whose
web server starts, and the removal of the Chroma plugins. The session
epoch stays at 79 and the Landscape epoch at 51, so 0.8.17 session and
Landscape stores open unchanged. Runs started under 0.8.17 cannot be
continued after the upgrade; see the upgrade notes. The dated entry does not
establish qualification, a published tag or an image.

### Upgrade notes

- **No schema epoch change.** The session epoch stays at 79 and the Landscape
  epoch at 51, and no table, column or CHECK changes, so 0.8.17 session and
  Landscape stores open unchanged. This authorizes no migration, reset,
  restamping or downgrade.
- **Upgrading from 0.8.16 or earlier: apply the 0.8.17 and 0.8.16 upgrade
  notes first.**
- **Breaking: Chroma support is removed.** The `chroma_sink` sink, the
  `rag_retrieval` transform (whose only retrieval provider was Chroma) and the
  Chroma collection readiness probe are gone, with the `chromadb` dependency.
  A pipeline, saved Composer session or web run that names `chroma_sink` or
  `rag_retrieval` is refused because the plugin is not registered, and
  pipeline settings with a non-empty `collection_probes` list are refused at
  load. Remove those nodes and the `collection_probes` entries before
  upgrading. Retrieval from Azure AI Search (`azure_ai_search`) is unaffected.
  Existing Chroma collections are not touched; read or export them with your
  own Chroma tooling. Audit records of earlier runs that used these plugins
  stay readable with `elspeth explain`.
- **Web file uploads now accept files up to 50 MiB by default.** The default
  `max_upload_bytes` (`ELSPETH_WEB__MAX_UPLOAD_BYTES`) moves from 104857600
  to 52428800 bytes. No deployment loses capacity: every request body was
  already refused above 10 MiB before it reached the upload route, so 10 MiB
  was the effective limit whatever the setting said. A deployment that sets
  `max_upload_bytes` now gets that limit for file uploads. A reverse proxy in
  front of the server must also allow bodies of that size; the bundled nginx
  configuration allows 100 MiB.
- **Finish runs before upgrading (canonical form v2).** New runs record the
  canonical version `sha256-rfc8785-v2`: byte values are hashed as base64 text
  and mappings that use reserved keys are no longer wrapped. A run recorded
  under an earlier canonical version cannot be continued:
  - `elspeth resume` exits 1 with the `not_resumable` event and the reason
    `canonical_version_changed`.
  - `elspeth join` on such a run exits 1 with `join_refused`, naming the
    version change.
  - A replay or verify run whose source run has an earlier canonical version
    is refused as an audit-integrity error (exit 4).
  - `elspeth explain` still reads earlier runs, checks stored payloads against
    their recorded SHA-256 and keeps their recorded hashes. Export keeps each
    run's recorded canonical version.

  Let CLI runs finish before upgrading, or run them again afterwards.
- **Finish interrupted web runs before upgrading.** This release changes the
  application code a web run is bound to, so a web run admitted under 0.8.17
  is refused on resume as `IMPLEMENTATION_CHANGED` (implementation drift).
- **Sessions database: up to 12 connections per application process.** Each
  web process now has a second session-database pool of 2 connections, with
  no overflow, for lease renewal and release and the membership heartbeat.
  The main pool is unchanged (5 plus 5 overflow). On PostgreSQL, size
  `max_connections` for 12 per process across all replicas, plus Landscape,
  Jobs, probes and operator connections. These pools have no sizing setting.
  In-memory SQLite shares one engine and needs no action.
- **Changed:** when processing a row raises an audit-integrity or framework
  (Tier-1) error and the worker's claim lease, run membership or run
  leadership is found lost while that error propagates, or the membership
  fence refuses the failure bookkeeping for that row, `elspeth run`,
  `elspeth resume` and `elspeth join` exit 4 and print that error's
  traceback, with the coordination loss noted on it. No disposition is
  written for the abandoned claim.
- **Changed:** `elspeth join` refuses with `join_not_ready` (exit 1) while the
  run's graph registration is incomplete; retry once the leader has
  registered the graph. Before and after admission, join now checks the run's
  whole graph: its nodes, edges and plugin identities.
- **Changed:** the composer's credential check uses detector version 2. It is
  best effort: it matches known credential patterns. It checks each message
  sent to the model individually and checks prompt-file text before it is
  saved, as well as text entered into the pipeline. A prompt-file save
  containing credential-shaped text is refused with 422
  `credential_material_rejected`. A refusal says whether the text came from
  the model's output or from the user's or session's own content, and keeps
  the tool results and changes made earlier in the turn. Stored detector
  evidence written by this release records version `"2"`.
- **Changed:** a credential-refused composer MCP tool call is recorded as
  `ARG_ERROR` with category `credential_material` and a fixed refusal message.
  Its failed-argument evidence keeps a redaction marker, the exception class
  and the field count, and leaves out argument names and values. MCP sidecars
  written before this release are not rewritten.
- **Changed:** accepting a pipeline proposal that binds a prompt file over the
  inline limit answers 413 with `error_code` `prompt_file_too_large`, naming
  the node and the limit, and keeps the proposal pending. It used to answer
  500.
- **Changed:** a model call that a fence refuses its ordinary `calls` row (a
  lost item claim, membership or leadership) is recorded in the fence-refusal
  event's `context.refused_call`, with its identity, hashes, status, token
  usage and latency. Audit consumers that count attempted calls should read
  these refusal events as well as `calls`.
- **Changed:** the Composer's context-budget policy is now
  `composer.context-budget.v5`. Earlier turns already left out of an existing
  session stay out until the request is below 60% of the limit at the new
  rate. A model or tool dialect with no successful call yet is priced at 3.0
  bytes per token. `authored_refuted` now means the rate used differs from the
  fallback rate. Advisor review records may carry up to 3 `provider_attempts`
  (one size resend). With the byte maximum derived from the token limit (next
  entry), a token limit below 122,880 gives a byte maximum below the former
  fixed 983,040 bytes (960 KiB).
- **Changed:** `elspeth join` exits 0 when the leader finishes the run while
  the follower is still working. Before this release it could exit 4, or exit
  2 with "The run is incomplete", although the run had finished. Exit 2 now
  means there is no live leader while the run is still running. A follower
  that loses its run membership while the run is still running now exits 3,
  the eviction code in the exit-code table, where it previously exited 4. A
  script that read exit 4 from `elspeth join` as an eviction should check for 3.
- **Changed:** when `elspeth join` departs cleanly it names the run status it
  read: `run ended with status failed`, for example, where it always said
  `run completed`. The JSON `departed` event gains a `run_status` field; its
  existing field names are kept, and its `message` text changes as described.
  Exit 0 still means only that the follower departed cleanly, for any terminal
  status, so a script that needs the run's outcome should read `run_status`.
- **Changed (design change):** a pipeline that previously passed composer
  validation with only a "Contract check skipped" warning, but then failed
  when the run started, now fails composer validation. No pipeline that could
  run before is refused. Only pipelines the runtime was already refusing at
  run start are now refused earlier, at validation.
- **Changed:** when `ELSPETH_WEB__COMPOSER_PLANNER_MAX_REQUEST_BYTES` is not
  set, the Composer's request byte maximum is now derived from
  `ELSPETH_WEB__COMPOSER_CONTEXT_MAX_PROMPT_TOKENS` (8 bytes per token:
  1,600,000 bytes for a 200,000-token limit) instead of the fixed 983,040.
  An explicit value is used as set. If a proxy in front of your model gateway
  limits request bodies (nginx's default is 1 MiB), set the byte maximum
  below that limit.
- **Changed:** a request that a provider or proxy refuses with HTTP 413 is
  now a size rejection: it is sent once more with earlier turns left out and
  is never resent unchanged. This includes a 413 that the client library
  reports under another status: a 429 rate limit on the OpenAI route, or a
  400 on the direct Anthropic route. A 429 or 400 without an underlying 413
  is handled as before.
- **Changed:** a request a provider or proxy refuses as too large is now
  reported as too large, without a Retry button; an administrator can raise
  that limit.
- **Changed:** the Composer's context budget now prices a request at the
  bytes per token measured on the newest successful call to the same model
  and tool dialect (a call earlier in the same turn first, otherwise the
  session's stored calls), less a 10% margin, and at 3.0 when there is no
  such call. Before, it used 3.0. In both, the rate is lowered to the density
  the provider counted on an earlier call in the same turn, when that is
  lower. A recognised size
  rejection (over the context limit, or HTTP 413) is now resent once with
  earlier turns left out for planner, optional reply, advisor review and
  last-composition requests too, not only the compose loop. If the resend is
  rejected again, a compose-loop or planner turn is refused as too large,
  the reply is reported unavailable as before, and the review is recorded as
  a rejected request.
- **Added:** each Composer call's audit record now says what recognised a
  size rejection: a structured code, the HTTP status, the client library's
  context-window exception (which it can assign from the provider's message)
  or a fixed provider wording. Each context-budget record names the call it
  was made for (compose loop, reply, planner or escape hatch) and where the
  bytes-per-token density it was priced at came from. Advisor review calls
  have no context-budget record, so they carry neither. Records written
  before this release carry none of these fields; their absence means
  unknown.
- **Changed:** when a provider call fails, the composer's main loop and planner
  decide whether a retry's wait plus 5 s still fits before the deadline (the
  request's, or the planner's own time limit when that is earlier), and retry
  only if it does. This also applies to the failures they already retried,
  including a provider 503 and LiteLLM's general API error (see the 429 entry
  under Fixed). Below, "a 503" means any of these. When the retry does not
  fit, the main loop reports the provider failure at once. The planner, after a
  503 whose retry does not fit, waits until the deadline and reports a time-out
  instead of making one last call; after a 429 whose retry does not fit, it
  reports the provider failure at once. When the failed call used the last call
  the budget allows and another attempt remains, the planner reports a
  call-budget refusal at once, after a 503 or after a 429 whose retry would
  fit. On an escape-hatch turn, the planner reports the hatch's original
  exhaustion in place of the provider failure or the call-budget refusal, as
  it did before this release; the time-out still stands. The completion review
  keeps its existing immediate retry and does not retry a 429.
- **Do not enable a composer token quota yet.** With one configured, a failed
  provider call's usage is recorded as unknown, and that refuses the user's
  later model calls ("Token accounting is unavailable") until usage is
  reconciled. A retry after a transient failure is refused the same way. Since
  a 429 is now retried, a rate-limited turn with a quota configured waits for
  the retry delay, up to 30 s, before that refusal; before this release the 429
  was reported at once.

### Removed

- The `chroma_sink` sink, the `rag_retrieval` transform and the Chroma
  collection readiness probe, with the `chromadb` package and the fifteen
  packages only it required. `chromadb` carries a critical vulnerability with
  no fixed release (CVE-2026-45829) and three more, so the release image
  failed its vulnerability scan. `collection_probes` stays in the settings
  model and must be empty; no probe provider ships.
- The `chroma_rag`, `chroma_rag_indexed` and `chroma_rag_qa` examples and
  their examples-gate cases.
- The `chromadb` entries in `.trivyignore.yaml` and the matching pip-audit
  `--ignore-vuln` entries. The dependency audit now takes no exceptions. The
  main image scans take only the two base-image OpenSSL exceptions described
  under Publication and acceptance.

### Fixed

- Web file uploads honour `max_upload_bytes`. The request-body guard that runs
  before routing refused every body over 10 MiB, so a file between 10 MiB and
  the configured upload limit was refused with "Request body too large (max
  10 MB)" before the upload route could check it. Multipart file uploads
  (`POST /api/sessions/{id}/blobs`) now take a ceiling of `max_upload_bytes`
  plus 1 MiB for the multipart envelope, and their read deadline scales with
  that ceiling at the same minimum transfer rate. At most four request bodies
  over 10 MiB are read at once; another is refused with 503 and a
  `Retry-After` header, and the browser asks the user to try again. Every
  other request, including inline blob creation, keeps the 10 MiB ceiling
  and 30 second deadline. Image and PDF uploads keep their 5 MiB ceiling.

- The release container image can start the web server again. Since 0.8.14,
  `elspeth web` in the published image stopped with `AttributeError: module
  'os' has no attribute 'pidfd_open'`, because the CPython 3.14.5 build that
  the pinned uv 0.11.15 installs lacks `os.pidfd_open` and
  `signal.pidfd_send_signal`, which the web process watchdog needs. The image
  now installs CPython 3.14.10 with uv 0.13.10, whose build has both, and the
  image build refuses an interpreter that lacks either. The gateway image uses
  the same uv. CLI pipelines and installs from source were not affected.

- The release image no longer ships the bundled interpreter's own pip, which
  nothing in the image uses and whose vendored setuptools 70.3.0 the image
  scan reported (CVE-2025-47273). The runtime base moves to the current
  distroless Debian 13.8 image, which carries the fixed zstd library.

- Composer validation now refuses a step that requires named fields when it
  sits behind a queue or row_union whose inputs do not all guarantee them. The
  runtime build already refused these pipelines; the composer reported them
  valid with a "Contract check skipped" warning, so the failure appeared only
  at run start.
- If the runtime check behind `diff_pipeline` failed internally after an
  earlier tool call in the same turn had changed the pipeline, that change was
  dropped instead of being saved with the failed turn. It is now saved, as it
  already was when a tool handler crashed.
- When a stored conversation row fails the composer's history integrity
  check, the error now names the row (id, sequence number, role), so the
  damaged row can be found.
- The composer's main loop and planner now retry a provider 429 within the
  request's deadline, after 1 s and then 2 s. Where LiteLLM keeps the
  provider's Retry-After header, which was measured only on Bedrock, they wait
  for the longer of that header and the 1 s or 2 s step, when the header is
  30 s or less; a longer Retry-After is not retried. A quota or credit refusal
  arrives as an ordinary 429, so it is retried within the same bound before it
  is reported. On the OpenAI and Anthropic routes a provider 500 and connection
  failures are still not retried, because LiteLLM reports a failure to read an
  already billed response the same way. On the OpenRouter route LiteLLM
  reports all of these as a general API error, which was already retried
  before this release and still is. On the Anthropic and Bedrock routes a 403
  in the composer's main loop now tells the user to check provider access; the
  planner still reports it as the provider being unavailable. On the OpenAI and
  OpenRouter routes LiteLLM reports a 403 as a general API error, so it is
  still retried and reported as unavailable.
- When a planner reply was withheld because the cost of an earlier model call
  in the same request could not be confirmed, the notice blamed "the existing
  request limits". It now names that cause. The withheld-reply notice also no
  longer claims "Saved draft progress remains available" when the pipeline
  draft is empty. Both corrections also apply to the existing withhold after a
  provider 503.
- A batch attempt that had already timed out and been evicted no longer stops
  later processing when its row fails late: the ordinary late failure is
  discarded and the row keeps its original disposition. A late Tier-1 error
  still stops the run.
- When a sink or failsink boundary check fails during a re-drive, only the
  batch's fresh rows fail. Rows recovered from an earlier attempt keep their
  recorded effects and outcomes.
- Web recovery treats a run whose leader seat has expired like a released
  one, so a dead owner's run is no longer held back from recovery.
- Lease renewal and the composer's poll, reap and claim loop retry a
  transient database error while another attempt still fits the lease
  window, up to five in a row, before giving up.
- A closing session operation releases its own fence after its renewal fails
  or expires, once its work has stopped, without waiting for recovery. The
  composer reaper settles its own lapsed job the same way.
- An expired fork or revert receipt no longer blocks archiving a session.
  Rejoining an archived fork parent answers 404, and the confirmation says
  archived sessions cannot be reopened.
- When an authentication audit write fails after its HTTP caller has
  disconnected, the server logs `Abandoned auth audit failed` at ERROR with
  the original exception.
- A turn that starts with an empty pipeline and fails to build no longer
  reports that the pipeline was emptied; it reports the failed build.
- The file list no longer claims a file is missing, or that the list is
  empty, before the session's list has been read. A list that failed to load
  or was cut short shows "File name unavailable". A refused upload, delete or
  download no longer disables Edit file, and the list's Retry stays with the
  list failure.
- The composer's splice refusals tell errors the insertion introduced apart
  from standing errors whose wording changed. The composer instructions and
  the `splice_transform` description say that a set or splice must leave the
  whole pipeline valid.

### Examples

- The `multi_worker` and `multi_worker_showcase` examples hold each worker's
  first row until every requested worker has joined and holds live work, for
  at most 60 seconds (less if the lease would expire sooner). `WORKERS + 1`
  must fit in the first fan-out, and a launcher stops a worker that does not
  respond to TERM within a few seconds. Run them through their `run.sh`.
- The `rate_limited_llm` example's ChaosLLM command passes `--no-burst`.
- `scripts/examples-gate.sh` runs every offline example in a sandbox without
  network access (it needs bubblewrap) and checks each documented result.

### Publication and acceptance

Automatic image publication from main remains held. The 0.8.18 tag and
container publication follow successful required checks and the protected
merge. Operator signing, live-provider acceptance and deployment remain
separate steps.

The main image scans accept two High findings that have no fixed package:
CVE-2026-107494 and CVE-2026-124709, denial-of-service defects in OpenSSL's
QUIC implementation, in the distroless base image's Debian 13 `libssl3t64`
3.5.9-1~deb13u1. The exceptions in `.trivyignore.yaml` cover only that package
version, on both architectures, and expire on 2027-02-28. Nothing in the image
links the system `libssl`, the bundled Python uses its own OpenSSL with no
QUIC interface, and ELSPETH has no QUIC or HTTP/3 dependency. The gateway
image scans take no exceptions.

---

## 0.8.17 - 2026-11-23

A hotfix for 0.8.16: three Web Composer fixes for large pipelines and
prompts held in files. The session epoch stays at 79 and the Landscape epoch
at 51, so 0.8.16 session and Landscape stores open unchanged. The dated entry
does not establish qualification, a published tag or an image.

### Upgrade notes

- **No schema or stored-data change.** No schema epoch changed and no stored
  data is migrated, reset or rewritten. Existing 0.8.16 session and Landscape
  stores need no action. This authorizes no migration, reset, restamping or
  downgrade.
- **Upgrading from 0.8.15 or earlier: apply the 0.8.16 upgrade notes first.**
- **Finish interrupted web runs before upgrading.** A web run is bound to the
  application code it was admitted under, and this release changes that code.
  A web run admitted under 0.8.16 is refused on resume as
  `IMPLEMENTATION_CHANGED` (implementation drift): drain in-flight web runs
  before upgrading, or run them again afterwards. No plugin file changed, so
  the plugin policy hash is the same as 0.8.16's.
- **Composer tool description.** The `get_pipeline_state` description gains
  one sentence, so the planner's fixed prompt grows slightly. The composer
  still offers 48 tools.
- **Advisor instructions.** One sentence is added to the advisor's evidence
  header (below), so the advisor's fixed prompt grows by about 100
  characters.

### Fixed

- **The planner can read exact state on a large invalid pipeline.**
  `get_pipeline_state` reads that name a field, a since-start window or a
  component used to be refused once the pipeline's validation list alone was
  larger than a page, so the planner could not read the values it needed to
  repair the pipeline. Such reads now return the exact values with a short
  validation summary (the error and warning counts and the first few
  entries). A whole-state read with no arguments is still refused when it
  does not fit, and its message now tells the planner to name a component.
- **Saving prompt files in the editor reads each file once.** Saving a node
  that holds several prompt files re-read every bound file once per file
  under the session lock. The save now passes the file versions it has
  already resolved to the approval record, so the work no longer grows with
  the square of the file count. Approval records are unchanged.
- **Advisor checks no longer fail on a long prompt file.** Where the prompt
  guard enforces its per-text character limits (a guard is configured, or the
  guard mode is `required`), a bound prompt file the user did not write and
  whose text is too long to screen in one piece made every advisor check
  fail while the file stayed bound. The advisor is now told that the file is
  too long to screen (`text=unavailable:too_long_to_screen`) instead of being
  sent its text, and is instructed never to flag a step or withhold a reply
  for that reason alone. Where the limits are not enforced, the text is sent
  as in 0.8.16.

### Publication and acceptance

Automatic image publication from main remains held. The 0.8.17 tag and
container publication follow successful required checks and the protected
merge. Operator signing, live-provider acceptance and deployment remain
separate steps.

## 0.8.16 - 2026-11-22

Web Composer fixes for large pipelines, long sessions and prompts held in
files, bounded advisor and prompt-guard requests, less redundant per-row engine
work, and LLM gateway logging. The session epoch stays at 79 and the Landscape
epoch at 51, so existing 0.8.15 session and Landscape stores open unchanged.
The dated entry does not establish qualification, a published tag or an image.

### Upgrade notes

Schema and stored data:

- No schema epoch changed and no stored data is migrated, reset or rewritten.
  Session epoch 79 and Landscape epoch 51 are unchanged from the previous
  release; this release adds no schema-epoch cutover, and no table is added or
  altered. Existing 0.8.15 session and Landscape stores need no action, and
  the 0.8.15 cutover guidance continues to apply to older stores. This
  authorizes no migration, reset, restamping or downgrade.
- **Upgrading from 0.8.14 or earlier: apply the 0.8.15 upgrade notes first.**
- Context-budget records written from this release carry a different
  `policy_hash` (the policy's schema string changed), and compose-loop records
  may carry `over_estimate` and `max_prompt_tokens`. The record of a compose
  call retried after a provider context-length rejection carries
  `retry_after_provider_rejection: true`, and `stubbed_tool_call_ids` is
  always empty in new records. Records written by 0.8.15 still load.
- Advisor call records now fill `max_completion_tokens_requested` with the
  completion cap that was sent (it was null on advisor rows). No field is
  added to the advisor call record.
- Prompt-guard audit records are written at `schema_version` 2, with
  `units_scanned` and `units_reused`. Version 1 records still load.
- Composer guidance and tool text grew by about 21 KB over 0.8.15 (skill
  +12,786 bytes, tool definitions about +8,500 bytes), about 7,000 estimated
  tokens on every composer request, so on very large turns history shedding
  starts correspondingly earlier. `composer_skill_hash` changes with the
  skill text; it is a provenance field on review rows and gates nothing.

Behaviour you will see:

- **Web runs admitted under 0.8.15 do not resume.** The `reference_join`
  plugin changed, and every web deployment authorizes it, so the compiled
  plugin policy hash changes. A web run admitted under 0.8.15 is refused on
  resume as `POLICY_CHANGED` (`admitted_policy_changed`): finish interrupted
  web runs before upgrading, or run them again afterwards. A run approval is
  bound to the policy hash, so one recorded under 0.8.15 must be given again.
  The stores themselves open unchanged.

- **Long inline prompts belong in files.** A Composer edit that adds or changes
  an inline LLM prompt (`system_prompt`, `prompt_template` or a query
  `template`) holding more than 100 words or 1,000 characters of prose
  (template tags are not counted) is refused with `inline_prompt_too_long`,
  and the composer puts the text in a file instead. Existing long inline
  prompts still validate and run, but the composer cannot change them in
  place: copy the text (see the new Copy button) into a file and bind it.
- **An inline prompt the template check refuses is now an error.** An inline
  prompt over the size limit for one template, nested too deeply or holding a
  number literal too long to read makes the pipeline invalid at authoring, with
  an error on that step. It used to be valid with a warning that named only an
  exception class.
- **Size limits changed.** One prompt template may now be up to 64 KiB (was
  16 KiB). A pipeline may hold up to 4 MiB of text in attached files (was
  1 MiB), counting a file once for each place it is bound; each file is still
  limited to 256 KiB. A file attached at a template position must fit the
  64 KiB template limit. The resolved configuration of a run may hold up to
  16 MiB of text, counted as text rather than as escaped YAML
  (`resolved_pipeline_config_oversized`).
- **YAML import refusals.** Importing YAML whose attached text is over a size
  limit is refused with HTTP 413 `prompt_file_too_large` and nothing is
  imported. An incomplete file marker is refused with 400
  `malformed_inline_blob_content`, and a prompt file that cannot be verified
  with 409 `import_prompt_file_unverified`. These cases used to fail with a
  server error.
- **Run start.** A run whose source, sink or retrieval step holds a file
  reference where a local path belongs is refused with the usual 422
  `pipeline_validation_failure` naming the step, instead of a 500.
- **File list API.** `GET /api/sessions/{id}/blobs` now returns 100 files by
  default (was 50); the maximum is still 500.
- **Composer tools.** The composer offers 48 tools by default (was 47; adds
  `report_composer_bug`). `list_transforms` is now a five-key selection index;
  a plugin's configuration comes from `get_plugin_schema`, which gains
  `usage_when_not_to_use`. `get_pipeline_state` gains four optional arguments
  and bounds large reads. `patch_node_options` refuses a `queries` value that
  leaves out an existing query. The duplicate-consumer repair suggestion
  carries facts only. `upsert_node` gains `routing_only`, which rewires an
  existing transform without re-sending it and returns a `routing_update`
  receipt instead of the component. Clients or tests that pin these tool
  results must follow; see Web Composer below.
- **Requests that fit are sent.** A composer or planner request under the
  configured request byte maximum is now always sent, even when its token
  estimate is over `composer_context_max_prompt_tokens`. Only earlier turns of
  the conversation are left out to stay under the estimate; nothing of the
  turn in progress is left out or replaced by a stub, so a turn whose own
  content is over the byte maximum is refused rather than cut. A compose
  request the gateway or model rejects as too long is sent once more with
  every earlier turn left out. If that is rejected too, or there was no
  earlier turn to leave out, the turn reaches the user as the size refusal
  `context_budget_exceeded`, not as a provider outage; a planner request
  rejected as too long is refused that way at once. This replaces the 0.8.13
  behaviour: tool results of the turn in progress are no longer shed, a
  request over the token estimate is no longer refused, advisor requests are
  now bounded, and a provider context-length rejection is retried once.
- **Advisor requests are bounded by age, not stopped by size.** The advisor
  now sees earlier turns by age within a fixed budget; when a review's size
  estimate is over `composer_context_max_prompt_tokens`, older turns are left
  out first. A review still over the estimate is sent, as composer and planner
  requests are, and the provider judges its own limit; see Advisor below.
- **Advisor reply cap and timeout defaults changed.**
  `ELSPETH_WEB__COMPOSER_ADVISOR_MAX_COMPLETION_TOKENS`
  (`composer_advisor_max_completion_tokens`) now defaults to 16384 (was 8192)
  and `ELSPETH_WEB__COMPOSER_ADVISOR_TIMEOUT_SECONDS`
  (`composer_advisor_timeout_seconds`) to 180 seconds (was 60). Each advisor
  call still waits at most the time left in the turn. An explicit setting is
  used as given. A cap above the advisor model's output limit may be rejected
  by the provider, and startup cannot detect it.
- **Small edits are reviewed on what they changed.** The advisor judges a
  small edit by the steps the edit added and those whose untrusted input it
  changed. A condition already present on steps the request did not name (for
  example an LLM step without a prompt-injection shield plugin) no longer
  blocks the edit or leads the composer to change those steps; the reply
  mentions it instead. Review cards already waiting from an earlier turn are
  not requested again when the edit did not change what they review.
- **Undoing a rewire does not restore an approval.** A review that a rewire
  re-opened must be approved again before a run, even after the route is put
  back.
- **A busy server no longer reports that it stopped.** A compose request that
  loses its hold on the session while the server keeps running now ends with
  HTTP 503 "This request stopped because the server was too busy to keep its
  hold on the session." and a diagnostic id. Any other request that ends
  without a result while the server is running gets the generic failure with a
  diagnostic id. "The server stopped while composing this request" is now
  reported only when the server restarted or the request belonged to another
  web process.
- **New warning log lines:** `session_operation.renewal_slow`,
  `composer_operation.event_loop_lag`,
  `composer_interpretation.surface_skipped_runtime_findings` and
  `composer_interpretation.surface_skipped`; see Operations below.
- **Prompt guard calls change shape.** The user prompt is inspected in its own
  call, and text the guard service already allowed in the session is not sent
  again, so the number of guard calls no longer grows with the conversation.
- **New setting.** `ELSPETH_WEB__COMPOSER_VALIDATION_REUSE_ENABLED` (default
  `true`) lets the composer reuse validation results within one compose call.
  Set it to `false` and restart to turn reuse off.
- **Readiness.** `/api/ready` still checks every database connection on every
  probe, but runs the schema check at most once every 60 seconds.
- **LLM gateway logs.** The gateway container now writes its log events to
  stderr unless the `elspeth_llm_gateway` logger is already configured, and the
  `completion` event carries token counts.
- **LLM audit view.** `GET /api/sessions/{id}/messages?include_llm_audit=true`
  now also returns end-of-turn advisor review rows; see Advisor below.

### Web Composer: prompts and files

- Binding a file to a step's `prompt_template` with `wire_blob_inline_ref`
  now replaces whatever prompt was there, including a structured prompt with
  defined terms. The old prompt's term reviews are superseded and the file gets
  its own review. This replaces the 0.8.15 statement that a structured prompt
  could not be switched to a file. Writing a file marker directly onto a
  structured prompt by any other route is still refused, and the refusal now
  names `wire_blob_inline_ref` as the call that does it. When asked to replace
  A with B, the composer no longer asks whether to keep A's approvals.
- A structured prompt can be replaced with new plain text: send
  `prompt_template` with `prompt_template_parts: null` through
  `patch_node_options`, `upsert_node` or `set_pipeline`. The old parts and term
  reviews are removed and listed in `superseded_review_ids`, and the new text
  gets its own review card. A step re-sent with its own prompt text keeps its
  structure, term definitions and approvals, and the result names it in
  `prompt_unchanged_node_ids`.
- A `patch_node_options` change whose `queries` value leaves out a query the
  node already has is refused with `queries_patch_omits_existing`, naming every
  omitted query, instead of silently deleting them. Send every query to change
  one, or send the whole node with `upsert_node` to remove one;
  `queries: null` still removes every query. A patch that also replaces the
  prompt is refused whole.
- A step that reads an attached file keeps its authoring guarantees. A
  file-backed LLM prompt (before and after its review is approved), a
  `file_inject` entry held in a file, and steps that take their settings from
  an operator profile no longer cause every later step to be refused with
  "Producer guarantees: (none)". Such a step is reported with a
  `contract_probe_deferred` notice naming it and the fields it adds, and its
  contract is checked on the file's bytes before the run starts. A field that
  an attached file could add is left to that check; a field nothing in the
  pipeline could supply is still an error, and the source data-contract review
  is offered for it. An output that needs such a field is refused at authoring
  as its inline twin is, instead of being shown as valid and then refused by
  the run.
- An attached file placed where a local file path belongs (a source or sink
  path, or a retrieval step's persist directory) is refused when the pipeline
  is edited, with a message naming the step and option.
- Opening a saved pipeline in which a batch step declares input fields reports
  the problem instead of failing.
- Template refusals are typed and name their position. A prompt over the
  template limit, nested too deeply or holding a number literal too long to
  read is refused with a message naming the step and option (and, for size,
  the size and the limit), never quoting the text. This applies to inline
  prompts, prompt files, query templates and the LLM source. Attaching a file
  over the template limit at a template position is refused at once. Saving a
  prompt file, or making a substring edit, that would take a template over the
  limit is refused with the size and the limit. A saved pipeline holding
  template text the engine refuses now opens and reports the step; it used to
  fail to open, and a turn on it failed with an unexplained error.
- A pipeline refused for the total size of its file-held text says the total,
  the limit and the number of file bindings, and the composer is told which
  limit applied and to shorten the named files, not that session storage ran
  out.
- Web validation judges a pipeline's size by its text, so prompt files in any
  language validate up to the file-text limit. Preflight no longer re-reads
  file-held prompt text through YAML.
- YAML import: re-importing your own export, or importing YAML whose source is
  bound without a `mode`, no longer hides the session's prompt files or fails
  with a server error. Import refusals name the whole field path (at most five,
  then a count of the rest) and, for a file that cannot be verified, the
  step's file-backed prompt fields.
- `set_pipeline` accepts an `inline_blob` at a prompt field and stores it as a
  prompt file; an exact retry reuses the stored file.
- Under explicit approval, a response carrying several pipeline changes is
  refused with guidance to send the first change alone and each next one after
  the user accepts the one before, instead of rebuilding the whole pipeline in
  one `set_pipeline` call. A pipeline between approved changes does not have to
  validate; expect one approval per change, with intermediate versions that may
  show errors. Creating a prompt file with `create_blob` comes first, in an
  earlier response.
- The composer edits an existing pipeline with the narrow tools and sends a
  whole `set_pipeline` only for a pipeline of five nodes or fewer, or when no
  narrow tool can express the change. A failed call is retried as the same
  call. Tool descriptions list every review term the model can author, and a
  validation entry's `error_code` is documented as optional.
- The composer can now clear a pipeline's description: `set_metadata` takes
  `description: null` or an empty string, and a field left out is unchanged.
  Its result lists the fields that actually changed (`changed_fields`). When
  nothing changed it says so instead of reporting a successful edit, so the
  composer no longer tells you it removed something it did not. A pipeline
  name can be replaced but not cleared: `null`, an empty name or a
  whitespace-only name is refused.
- Editing an LLM prompt's wording no longer resets the vague terms you already
  approved. A term whose wording slot, definition and evidence are unchanged
  keeps its approved definition. The prompt review card reopens instead,
  showing each kept definition in place, and the pipeline does not run until
  you approve it. A term that was removed, renamed or re-drafted is reviewed
  again, as before.
- Wiring a file onto one query's template while the node's main prompt has a
  term review still pending is now refused, with the steps to fix it (approve
  the pending term, then wire the file again). Binding a file to the node's
  main prompt is still the way to replace the prompt for every query.
- A pipeline whose bound file's stored content no longer matches its record
  (changed or missing on disk) is now reported as a validation problem on that
  file, instead of failing with a server error when you validate or run it.
  Upload the file again and rebind it to recover.
- In sessions where changes need approval, accepting a proposed prompt, model,
  prompt-file or rewire edit now shows its review card at once, instead of
  leaving the pipeline blocked with nothing to approve. The card is saved in
  the same step as the accepted change. A card left out (a prompt file over
  the inline size limit, or a review the writer refuses) is logged once, as it
  is for automatic saves.
- On an LLM step whose prompt has parts, the exact `set_pipeline` arguments
  read and the applied-component echo no longer carry the prompt review's
  stored draft, which keeps the wording from before a term was amended.
  Writing that read back through `set_pipeline`, `upsert_node` or
  `patch_node_options` keeps the approved prompt review and the stored order
  of review rows.
- The prompt-injection shield advisory is now given once per distinct advisory
  instead of once per unshielded LLM node. It still names every affected node.
  On a 25-LLM chain the advisory shrinks from 13,337 bytes to 1,419 on every
  tool result and state message. A graph with one unshielded LLM node sees the
  same entry as before.
- After a reply stage (the review-card handoff), the advisor no longer
  receives every tool call and tool result of the turn twice. The second copy
  was quoted text, where the redactor could rewrite call identifiers so they
  no longer matched their originals. The request sent to the model is
  unchanged.
- Changing a JSON output's options no longer tells the composer that the
  output's write-failure choice is missing when one is already saved.
- After changing one option of a source or an output, the composer is no
  longer given advice about options the change did not touch, such as a
  reminder about a fixed schema it set earlier.
- When you ask the composer to empty the pipeline (for example, to remove its
  source and output), the reply no longer says the composer failed to build
  and asks you to retry. It says the pipeline is empty and needs a source and
  an output.
- Moving a pipeline source onto another uploaded file no longer erases the
  source's description. The composer is told the description was kept, so it
  no longer reports the source as otherwise unchanged when that description
  may name the earlier file.
- When the composer sends a malformed content hash to a file-reading tool, for
  example the text "null" instead of an empty value, the refusal says what to
  send instead of only "Validation failed".
- A reference-table lookup step with a required option left out (such as its
  table or key field) reports the option as required instead of as the wrong
  type.
- The composer's guidance says how to create a reference-table lookup step
  with its uploaded table in one call, and how to replace a table that was
  written in as text.
- When an edit's result cannot show the stored component (for example, on a
  pipeline whose uploaded-file source has its own name), the result says so in
  one line and names how to read it, instead of leaving it out silently. The
  composer is also told when the exact pipeline-authoring document cannot be
  produced for the current graph.
- The composer's output tool states that an output may be fed by any route
  that sends rows to it, including a step's error route.
- The composer's guidance states when a step cannot be inserted between two
  others in one call (either neighbour has its own error route), and the
  refusal says how to make the same insertion in two steps.
- The composer no longer brings up the suspected-bug reports it files for the
  maintainers. If you ask about a report file it says plainly what it is, and
  it still tells you when something it said earlier turns out to be wrong.
- `upsert_node` accepts `routing_only=true` to rewire a step without re-sending
  it. It changes only an existing transform's `input`, `on_success` and
  `on_error` and keeps its plugin, options (file-held prompts included) and
  description as stored. Any other field, an explicit `null` route or a step
  that is not a transform is refused with `routing_only_edit_invalid`. The
  result carries a small `routing_update` receipt instead of the component and
  names each review the rewire re-opened (`reopened_reviews`, up to 32, with
  the full `reopened_review_count`). A prompt-shield review, or the disclosure
  of an auto-wired control, re-opens when the rewire changes what it binds and
  must be approved again before a run; putting the route back does not restore
  it. The proposal card and its diff show the rewire, not a replacement. See
  `docs/reference/composer-tools.md`.
- The composer no longer requests a review card again when an earlier turn
  already raised it and this turn changed neither its step nor, for a
  prompt-shield recommendation, any step upstream of it. That card is still
  waiting. Every requirement the turn staged or changed is still requested.
- After a refused edit, the next successful edit reports only the errors and
  warnings that edit added or fixed. It no longer lists the refusal as
  resolved, or every standing finding as new after a refused full replacement.
- The duplicate-consumer validation error names every step reading the
  connection, not only the first two. Its repair suggestion now states only the
  connection and the ids of the steps reading it, with no ready tool calls or
  whole nodes, and says to change only the input bindings and keep each step's
  options; the composer builds the fork itself.
- `list_transforms` returns, per transform, only `name`, `description`,
  `capability_tags`, `web_config_authority` and `policy_capabilities`, plus the
  prohibited list and `details_tool`. `get_plugin_schema` returns a plugin's
  options and now its `usage_when_not_to_use` text.
- `get_pipeline_state` gains `field_path`, `offset_chars`, `expected_sha256`
  and `since_start`. It can return the net changes since the turn began, and a
  large read becomes a structural overview: single values are read by
  `field_path`, and long values come in pages tied to a content hash. A stale
  or missing hash is refused. A read is bounded at 32,768 bytes.
- `list_blobs` and `list_composer_blobs` still show the 50 newest files, and
  now say when more exist (a `post_call_hints` entry starting
  `Incomplete list:`) so the model does not treat an unlisted file as missing.
- A successful `get_blob_content` or `read_attachment` result no longer
  carries the pipeline's validation block, so standing validation findings no
  longer stop a prompt file from being read.
- New tool `report_composer_bug` records a suspected mismatch between the
  composer's guidance and a tool's behaviour. Each report is one session JSON
  file (UTF-8, at most 16,384 bytes; at most 20 per session, freed by deleting
  one) marked suspected and unverified, and the call changes nothing else. It
  runs immediately in approval mode, like `create_blob`.
- A question or other message that changes nothing no longer fails with "could
  not verify this session's audit trail" when the pipeline has a prompt held
  in a file with an open review card and the previous message also changed
  nothing. Once it started, it failed on every following message until the
  pipeline changed or every card was resolved.

### Web UI

- A Copy button beside each inline prompt (system prompt, prompt template and
  each query template) in the node inspector, the specification view and the
  prompt review card copies the exact stored text, so a long inline prompt can
  be moved into a file.
- The prompt editor opens, edits and saves each file on a step with several
  prompt files. Saving one keeps the step's other prompt files approved. It
  opens inside the row of the prompt it edits, follows a file that changes
  while open, and keeps unsaved text when you select another step or the
  editor closes ("Your unsaved text is kept").
- The prompt review card names each prompt's file under its own heading, and
  no longer says the LLM wrote the instruction when the whole prompt is a file
  a user supplied.
- The file list loads every file in the session (up to 10,000), not only the
  newest 50, so older prompt files no longer read as "not in this session".
- The Workflow panel gains a Files section listing each file the pipeline
  uses, with the step and fields that use it (one row per step), Show node and
  Edit file actions, and a "Filter by file or step" box. Files no step uses are
  listed only in the file manager. The file manager gains a wiring pad that sends
  your chosen prompt connections to the composer as an ordinary chat request,
  and can filter files.
- The inspector names a source or sink step's file.
- Hide or show the conversation from the left end of the title bars, or with
  Ctrl+\.
- Refusals and failures now say what happened where you are looking:
  - A YAML import refused because the paste contains a credential says so and
    tells you to use a secret reference, instead of claiming the paste is empty
    or too large.
  - A refused chat upload says why (quota, size or file type) next to the
    upload button, instead of sending you to the file manager.
  - Archiving or renaming a session that the server refuses shows the server's
    reason, for example "Cancel the run first.", instead of "Please try again."
  - If starting a run loses its connection, the message says the start could
    not be confirmed and asks you to check Run history, instead of pointing at
    results that may belong to an earlier run.
  - When your sign-in expires, the sign-in page says it expired and asks you to
    sign in again. Unsent chat and unsaved prompt text is not kept.
- Recovery in place:
  - If creating a new session fails while Composer is working, the current
    session keeps receiving that turn's updates instead of staying busy.
  - A prompt file that fails to load in the editor can be retried in place,
    and the disabled Save says why.
  - If the tutorial's audit summary fails to load, a Retry button loads it
    again.
- The session picker and its search include all your sessions, not only the 50
  most recently updated.
- Pressing Enter to confirm an input-method candidate (for example Japanese,
  Chinese or Korean) no longer sends a half-typed chat message.
- Uploads show that they are in progress: chat says "Uploading <file>…" and
  the Upload buttons are unavailable until the upload finishes.
- The Composer guide and user manual now say that approval mode cannot be set
  or seen in the web UI and is switched only through the session preferences
  API.

### Large pipelines and performance

- The composer's size estimate prices every byte at the shipped rate
  (3 bytes per token, or the provider's measured density when that is
  denser), so a large pipeline keeps its conversation history when it fits.
  Content already left out of a request can be left out again in the same
  call, so a request that fits without it is no longer refused or stopped with
  an internal error.
- Only earlier turns of the conversation are left out to fit the context
  budget. Every round of the turn in progress (its tool calls and tool
  results, on the compose loop and its reply stage, the planner and the
  planner's escape-hatch transcript) is sent whole, and a tool result is no
  longer replaced by an omission stub. A request still over
  `composer_context_max_prompt_tokens` once every earlier turn is left out is
  sent and recorded as over the estimate. Only a request over the request byte
  maximum is refused, so a turn whose own content is over that maximum is now
  refused rather than cut. The context estimate follows the latest call of the
  turn. `stubbed_tool_call_ids` in new LLM-call records is always empty;
  records written by earlier releases keep their values and still load.
- A provider "input is too long" rejection is recognised even when the gateway
  reports it under a generic or unfamiliar error code. The provider's own
  reason is still shown only when `composer_expose_provider_errors` is on, and
  the call record keeps the closed reason `context_length_exceeded` without
  provider text.
- When the provider or gateway rejects a compose request as over the model's
  context limit while earlier turns are still in it, the request is sent once
  more with every earlier turn left out, instead of the turn being refused,
  and the user sees the usual notice, once per turn, "Earlier conversation is
  no longer visible to the composer." Those turns stay out for the rest of the
  turn. Only if the retry is rejected too, or there was no earlier turn to
  leave out, is the turn refused as too large for the model. Such a turn makes
  two provider calls; both are recorded, and the retry's context-budget record
  carries `retry_after_provider_rejection: true`. The planner, the advisor,
  the reply stage and the last-chance composition call do not retry; a planner
  rejection reaches the user as a size refusal.
- Long sessions no longer fail edits with "The server stopped while composing
  this request" while the server is running. Building the advisor's
  prompt-guard request took time that grew with the square of the session's
  length and ran on the event loop, so on a long session it could hold the
  loop long enough for the session's hold to lapse. That work is now linear,
  and the request is built once per advisor call, after the transcript is
  shaped, in the worker pool; the stored history's redaction is reused while
  it is unchanged. What is redacted, scanned and sent is unchanged. A request
  that does lose its hold now says so; see Upgrade notes.
- Approving a prompt review card for a step with many file-held prompts checks
  the step once for all of them and reads each file once, instead of once for
  every file on the step. Such approvals no longer slow down sharply as files
  are added or fail with a server error on a slow host. The approval rows
  written and the refusals given are unchanged.
- Within one compose call, validation of an unchanged pipeline is not repeated:
  the runtime preflight and the policy view's authoring check are reused until
  the pipeline, a referenced file, the secret inventory or a resolved path
  changes. A state whose own options wire a secret reference is never reused.
  Run admission always validates afresh. The reuse reads all attached files'
  records in one database transaction.
- Preflight parses the rendered pipeline YAML once instead of three times.
- Template checks cache their results across a whole validation walk, and the
  caches are bounded at 128 MiB in total per process, so long-running servers
  no longer grow memory without bound.

### Advisor

- Advisor requests no longer grow with the session. The advisor sees this
  turn whole, the previous three turns as the request and the reply shown, and
  older turns as the request only, newest first, within 8,000 tokens; an older
  request over 2,000 characters is shortened to its first 1,500 and last 500.
  The request states exactly what it leaves out. When a review's size
  estimate, based on a real earlier call, is over
  `composer_context_max_prompt_tokens`, the oldest earlier turns are left out
  until it fits; if it is still over with none left, it is sent anyway and the
  request records the estimate, the limit and `over_estimate`. A provider
  rejection of it is reported like any other request rejection.
- The advisor's completion cap now defaults to 16,384 tokens (was 8,192) and
  its per-call timeout to 180 seconds (was 60); a call still waits at most the
  time left in the turn. When a review runs out of its completion cap before it
  gives a verdict, the completion check now says so ("the advisor's reply ran
  out of room before a verdict"), names
  `composer_advisor_max_completion_tokens` and the cap that was sent, and
  advises raising it, instead of reporting a malformed response. Every advisor
  call record carries that cap in `max_completion_tokens_requested` beside its
  finish reason.
- On a small edit the advisor judges what the turn changed: the steps it added
  and the LLM steps whose untrusted input it changed. Inserting, removing or
  moving a step in front of an LLM step without changing the content it
  receives does not count. A condition only on steps the turn did not change
  is pre-existing: it does not block the edit or withhold the reply, the
  composer is told not to change those steps for it, and the reply reports it
  once. Violations the turn introduced are still flagged.
- The advisor is told plainly when a prompt is held in a file: the file's name,
  size and who wrote it. A file you wrote is not sent to the advisor; a file
  written by the composer, produced by a pipeline, imported from a shared link
  or copied by a session fork is sent and reviewed like an inline prompt. A
  valid file-held prompt is no longer described as invalid.
- The advisor reviews against the user's request and binding contracts, not
  against earlier assistant choices, but counts a proposal the user explicitly
  accepted as a requirement. A finding that does not apply can be answered with
  evidence, written for the user, instead of an edit.
- A newly flagged pipeline keeps its remaining review. The extra review round
  runs only when the turn changed the pipeline; if that round fails or its
  reply is withheld, the reply the first pass admitted is published, provided
  the pipeline and the session's files are unchanged since then.
- `GET /api/sessions/{id}/messages?include_llm_audit=true` also returns
  end-of-turn advisor review rows with `phase`, `pass_index`, `verdict`,
  `source`, `provider_attempts` and `publication_verdict`. The response header
  `X-Elspeth-End-Review-Rows-Omitted` gives the number of stored rows left out
  because they did not parse.

### Prompt guard

- Within a session, text the guard service has already allowed is not sent to
  it again; only new text is inspected, and the user prompt in its own call.
  Guard calls per turn no longer grow with the conversation. Reuse is keyed on
  the session, policy, mode, role, slot and the exact text; only a complete
  allow is reused, and a refusal, timeout or error never is. The record of
  allowed text holds digests only, lives in the web process that made the
  check (at most 20,000 units per guard), and is lost on restart. With several
  web workers, a unit of text is scanned once per process. Each guard audit
  record states how many units it scanned and how many it reused
  (`schema_version` 2). One deadline still covers the whole check.

### Engine

- Less redundant per-row work on the sink and gate paths, with no change to
  stored audit records, outputs or refusals. The sink executor no longer
  computes a sink-effect identity that the reservation recomputes;
  finalization members are copied only when recovery rebinds their ordinal and
  their output data is frozen once; gates hand their input token on instead of
  copying it.
- Fixed: a web run whose final status write to the session store took
  longer than 30 seconds could be recorded as failed although its pipeline
  had completed. The run thread now waits for the write's real result. If a
  write has still not finished after 60 seconds, or the server's event loop
  has stopped, the thread records nothing further for that run and the
  existing run recovery sets the status from the audit trail, at the next
  recovery pass or at startup. Until then the run shows as running. A new
  telemetry counter, `execution.loop_bridge_slow_total`, counts waits over 30
  seconds.

### Operations and LLM gateway

- LLM gateway: its metadata-only log events reach the container's stderr, one
  JSON line each, unless the operator configured the `elspeth_llm_gateway`
  logger. Two new events: `upstream_result` (status class and code) and
  `response_validation_rejected` (stage and a closed category; exception text
  is never logged). The `completion` event logs `prompt_tokens`,
  `completion_tokens` and `total_tokens` when the response reports them as
  non-negative integers, never content; this is a recorded exception to the
  logging policy because the gateway has no audit store of its own.
- LLM gateway: adapters may also log `stop_reason_category` and six response
  block counts (`content_block_count`, `text_block_count`, `tool_block_count`,
  `other_block_count`, `empty_text_block_count`, `malformed_tool_block_count`).
  These are categories and counts, never content; the built-in adapter does
  not emit them.
- `/api/ready` checks database connectivity on every probe and the schema
  against the current models on the first probe and then at most once every
  60 seconds, reporting the last `CURRENT` result between checks. A result
  that is not `CURRENT` is never reused, and a probe that cannot connect makes
  the next probe check the schema again.
- The `composer_operation.settled` log line carries the session id, operation
  id and the support diagnostic id. An audit-integrity failure adds one error
  line, `composer_operation.audit_integrity_failure`, with the error's class
  and a credential-filtered message of at most 512 bytes. Both point to the
  private failure record kept with the operation.
- `composer_operation.owner_unsettled` (error), written when a compose request
  ends without recording a result, now carries the session id, operation id,
  diagnostic id, the number of underlying failures and up to eight of them,
  each with its class, its cause's class and its message, credential-filtered
  and only when it is at most 512 bytes. No row data or prompt text is
  logged.
- Two new warnings show a held event loop before it costs a request its hold
  on the session. `session_operation.renewal_slow` is logged when a session
  hold renewal starts 2 seconds or more after it was due or takes 2 seconds or
  more; it carries the session, operation, epoch and kind, the hold and renewal
  interval, `start_late_seconds`, `attempt_seconds`, the worker pool's
  outstanding admissions and the outcome, never the hold's token.
  `composer_operation.event_loop_lag` (with `lag_seconds`) is logged when a
  probe that sleeps for half a second wakes more than one second late.
- The composer logs one warning when it skips creating review cards:
  `composer_interpretation.surface_skipped_runtime_findings` when the
  pipeline's runtime check reports problems (for example a stored file path
  outside the allowed directories after a data directory was moved), and
  `composer_interpretation.surface_skipped` when a single card could not be
  created. Each line names the session, state and, for a single card, the
  step and review kind, with the error codes or exception class but not their
  text. Before this, a review could stay pending with no card and nothing in
  the log to say why.

### Tooling

- New operator tools for acceptance runs against a deployment: a Composer
  edit battery (a planned run of small edits, each judged on its own, with
  50-edit plans and a structural add/swap/remove cycle around an LLM step), a
  generator for a wired-up large-graph fixture and its setup through the real
  routes, a real-graph battery, a copied-session prompt-review repair tool, a
  direct Bedrock streaming canary and a recovery-set capture. Each records
  sanitised per-call usage and timing. See
  `docs/runbooks/composer-edit-battery.md`.
- The edit battery gains a 35-edit file-binding plan
  (`composer_file_bindings.json`). Starting from an empty session, it uploads
  each file before the message that names it, has the composer connect and
  reconnect sources, reference joins, LLM prompts, system prompts, query
  templates and file-inject entries to uploaded and composer-written files,
  checks which file each binding points at and which kind of review card
  opens, and ends empty. Plans can now upload files, start from an empty
  session and use a pass rule for plans shorter than 50 edits.
- The battery's judge no longer counts an unchanged finding as new when the
  server spells it differently: a component named with or without its kind
  prefix (`node:`, `output:`, `sink:`, `source:`) and a pending review stored
  as a sentence or as its bare kind compare equal. A step whose query
  templates are held in files is judged as file-held, as the server does.
- The edit battery gains a prompt-wording plan
  (`composer_prompt_edits_50.json`): 54 chat edits to the file-held prompts of
  a 30-step graph, each judged byte for byte on the stored file, with file
  sizes, byte-exactness and output tokens recorded per edit.
- The battery's judge accepts an edit that keeps the edited component's own
  description true, reporting the rewrite as `own_description_corrected`
  instead of failing the edit.

### Publication and acceptance

Automatic image publication from main remains held. The 0.8.16 tag and
container publication follow successful required checks and the protected
merge. Operator signing, live-provider acceptance and deployment remain
separate steps.

## 0.8.15 - 2026-11-17

Executor hot-path fixes, Web Composer fixes and a release-pipeline repair.
Session epoch advances from 78 to 79 and Landscape from 50 to 51, so
deployments need explicitly new session and Landscape stores. 0.8.15
supersedes 0.8.14, which was tagged but never published as a GitHub release or
version-tagged image: its smoke test could not run on hardened CI runners. Everything in the 0.8.14 section below therefore ships for the first
time in this release, including its upgrade actions. The dated entry and
package version do not establish qualification, a published tag or an image.

### Upgrade notes

- API clients that approve prompt review cards must now send
  `reviewed_anchor`; see Web Composer below.
- **Upgrading from 0.8.13 or earlier: apply the 0.8.14 upgrade notes first.**
  ELSPETH now requires and runs on Python 3.14 only, startup refuses
  `JSON_LOGS=true`, and a run checkpointed under 3.13 refuses to resume under
  3.14. Drain in-flight runs and pending approvals before upgrading.
- A run interrupted before upgrading cannot be resumed after it: the
  schema-contract module changed, so the runtime manifest recorded at run start
  no longer matches and resume refuses (no data is changed; re-run or finish
  interrupted runs before upgrading).

Schema and stored data:

- Session epoch advances from 78 to 79; Landscape advances from epoch 50 to
  51. File-backed LLM prompts are reviewed, admitted only on the approved
  bytes, and the run records the hash of the prompt file it read. The session
  store adds `prompt_review_snapshots` (the reviewed file text and its
  identity, kept with the review event) and `prompt_file_approvals`
  (append-only approvals, whose latest row per binding is the admission
  authority); the Landscape store adds `run_prompt_inputs` (the approved
  prompt-file identity and content hash a Web run admitted, recorded when the
  run starts, in the same transaction as its run row and before any LLM call,
  with a foreign key to the run). The new tables are additive.
- Configure an explicitly new epoch-79 session target and an explicitly new
  epoch-51 Landscape target. Preserve epoch-78 session stores and epoch-50
  Landscape stores with compatible prior application access; 0.8.15 startup
  refuses to open them, and no 0.8.14 data is read across. The 0.8.10
  cutover guidance below continues to apply to older stores. This authorizes no migration, reset,
  restamping or downgrade. Drain and isolate old/new deployments; they cannot
  share session stores or replicas.

### Engine and runtime

- Executor hot-path fixes: `SchemaContract.version_hash()` is computed once
  per contract instance, and gates reuse the input hash recorded for the node
  state instead of hashing each row a second time. Constructing a
  `SchemaContract` with `fields` that is not a plain tuple now raises
  `TypeError`.

### Web Composer

- **Approving a prompt review card is bound to the text the card showed.**
  Every LLM prompt review card stores a review snapshot (inline prompts
  included), and `POST /api/sessions/{id}/interpretations/{event_id}/resolve`
  requires `reviewed_anchor` for prompt cards: the snapshot's `anchor` from
  `GET /api/sessions/{id}/interpretations/{event_id}/prompt`. A missing anchor
  is refused with 422 `prompt_review_anchor_required`; an anchor that is not
  the card's stored snapshot is refused with 409 `prompt_review_stale`, and
  nothing is written. Other review kinds must omit it (422
  `interpretation_review_anchor_unexpected`). API clients that resolve prompt
  cards must send the anchor.
- **An LLM prompt can be backed by a session file.** Pointing the prompt at a
  different file, or a change to the file's content, reopens the prompt review,
  and the run is blocked until the new text is approved. Each run uses exactly
  the approved bytes and records their hash. File-backed prompt reviews are
  always shown, including in a session that has opted out of interpretation
  reviews, and a forked session's file-backed prompts are reviewed again in
  the new session. A resume is refused if the run's prompt files were
  re-approved with different content after it started.
- **The inspector's prompt editor edits a prompt file in place.** Saving is
  your approval of the new text. A save is refused when the file backs more
  than one prompt (`prompt_file_shared_binding`), is not UTF-8
  (`prompt_file_encoding_unsupported`), changed since you opened it or its
  binding moved (`prompt_file_stale`, `prompt_file_binding_changed`; the
  request must carry `expected_sha256`), or while the node's review card is
  still waiting (`prompt_file_review_pending_inline`, 409).
- **Typed refusals for file-backed prompts.** A prompt that points at a
  session file is refused when the file is not plain text
  (`inline_blob_not_text`) or the prompt is a structured prompt
  (`prompt_template_parts_required`); switching a structured prompt to a file
  is not supported in this release.
- **New composer tools.** `inspect_prompt_targets` reports a prompt's length
  and SHA-256 (never its text), and `change_substring` applies exact,
  all-or-none substring edits to that prompt against that hash. Changing a
  prompt reopens its prompt review. The composer now offers 47 tools by
  default (was 45). `wire_blob_inline_ref` can bind a session file to a list
  entry by position, such as `options.queries.0.template`.
- **Limits and defaults changed.** Composer provider requests scan text values
  up to 2 MiB for credential material (was 256 KiB); larger values are still
  refused unscanned. `composer_runtime_preflight_timeout_seconds` defaults to
  60 s (was 5 s). Runtime YAML import, including the browser Import YAML
  dialog, accepts documents up to 524,288 characters (was 262,144).
- **Context budget estimate.** The composer's context budget estimates a
  request's size from the provider's own token count for an earlier call in
  the same exchange, plus every byte added since; requests carrying several
  large plugin schemas that were refused as over budget are now admitted.
  Composer LLM audit records gain optional anchor and pricing fields; records
  written by earlier versions still load.
- Fixes: the pipeline graph no longer blanks and redraws its connectors,
  exporting a pipeline as YAML no longer fails with a 409 when an option is
  backed by a session file, and selecting a source or sink no longer clears on
  every composer turn.

### Release pipeline

- The image smoke test runs on CI runners with a `0077` umask, which is what
  stopped the 0.8.14 tag build before release.
- The release image scan accepts the four chromadb 1.5.5 advisories that
  `pip-audit` already accepts (CVE-2026-45829, -45830, -45831, -45833) as
  version-scoped, expiring exceptions in `.trivyignore.yaml`. They affect the
  Chroma server, which ELSPETH does not run; the gateway image takes no
  exceptions.

### Publication and acceptance

Automatic image publication from main remains held. The 0.8.15 tag and
container publication follow successful required checks and the protected
merge. Operator signing, live-provider acceptance and deployment remain
separate steps.

## 0.8.14 - 2026-11-15

Python 3.14, Web Composer remediation and plugin fixes. ELSPETH now requires
and runs on Python 3.14 only; this release moves the packages, the images and
CI to it and corrects the behaviour that changed under the new interpreter. It
also carries the first part of the Web Composer remediation (withheld replies,
version history, `diff_pipeline`, credential handling, the tutorial, the batch
plugins and `report_assemble`), a fix that stops `elspeth purge` from deleting a
live share link's data, and a broad round of plugin fixes. The dated entry and
package version do not establish qualification, a published tag or an image. Not
run for this work: the PostgreSQL testcontainer suites, a live provider,
end-to-end browser tests and CI itself on the new single lane.

### Upgrade notes

These changes are breaking:

- **Runs admitted before the upgrade refuse to resume in the Web Composer.**
  Making the three batch plugins available on every install changes the
  compiled plugin policy hash, so a web run admitted under the previous policy
  is refused on resume as `POLICY_CHANGED` (`admitted_policy_changed`). Drain
  in-flight web runs before upgrading.
- **A Web Composer graph that feeds `report_assemble` straight into a `text`
  sink is refused at semantic validation.** The text sink diverts rows that
  contain a line break, so such a graph used to pass validation and then fail
  at run time. Put `line_explode` between them. CLI YAML and `report_assemble`'s
  emitted row shapes are unchanged.
- **Deploy the Web Composer backend and frontend together.** The version
  history response gains an `is_milestone` field that the new version menu
  reads. No schema changes and no stored row is rewritten.
- **Share links minted before this release keep working, but their data stays
  exposed to `elspeth purge`.** New share data lives in a separate `shares/`
  subtree of the payload store. Never point `elspeth purge --payload-dir` at
  `shares/`. See the Sharing section below.
- **Library entries published before this release must be republished before
  they can be forked.** Library payloads now live in their own
  `<payload base>/library` subtree, with no fallback to the parent store and no
  migration. Forking an older entry returns 409 `library_payload_unavailable`
  asking for a republish. Back up `library/` with the payload store, and never
  point `elspeth purge --payload-dir` at it.

- **Python 3.14 is required** for `elspeth`, `elspeth-lints` and the LLM
  gateway (and the gateway adapter template). Python 3.12 and 3.13 are no
  longer supported or tested. Locked dependency versions are unchanged; only
  the 3.12 and 3.13 markers and wheels left the lockfiles.
- **Startup refuses `JSON_LOGS=true`.** This applies to the CLI, the web
  server and both MCP servers. LiteLLM's JSON-logs mode logs unhandled
  exception messages verbatim through its own handler, which ELSPETH's log
  scrubbing cannot reach. Unset it; ELSPETH's JSON output has its own setting.
- **Drain in-flight runs and pending approvals before upgrading.** The
  runtime-validation manifest hash changes with the interpreter, so a run
  checkpointed under 3.13 refuses to resume under 3.14, and a web approval
  recorded under 3.13 no longer matches. The `database` sink's effect plan
  format also changed, so a batch prepared but not committed before the
  upgrade is refused.
- **The release image carries its own interpreter.** The runtime base is now
  `gcr.io/distroless/cc-debian13:debug-nonroot`, and the image carries CPython
  3.14.5, installed by the pinned uv under `/opt/python`, with the venv at
  `/opt/venv`. There is no `/usr/bin/python3` in the image any more. The
  builder is `debian:trixie-slim`. The gateway image is `python:3.14-alpine`.
  3.14.5 is the newest CPython the pinned uv offers; a later patch release
  needs a uv image bump.
- **Dataverse FetchXML runs recorded before this release cannot be replayed
  in verify mode.** The `Prefer` header is now part of the recorded request,
  so the earlier records no longer match. OData runs are unaffected.
- **Plugin configs and inputs that used to load are now refused.** Each was
  either a latent failure or silently wrong:
  - `reference_join` reference data containing NaN, Infinity or integers
    beyond 2^53.
  - Dataverse endpoints that are not HTTPS origins, or that carry a path or
    query; `select` entries that are not valid logical names; FetchXML with
    zero or several entities; a sink lookup whose key is not mapped
    (previously ignored).
  - Azure blob `account_url` values with a query string or fragment; put a
    SAS token in `sas_token`.
  - `batch_classifier_metrics` with a `positive_label` whose type differs
    from the data (for example `1.0` against integer labels), and baseline
    labels in the paired-preference, effect-size and experiment-compare batch
    transforms that relied on coercion (`2.0` no longer matches `2`).
  - In observed mode, a row key the S3 or Azure blob sink cannot encode in
    the CSV header is now a config error instead of a row failure.
  - A non-text codec (base64, hex, zlib, rot13) in any plugin `encoding`
    option (sources, sinks, the blob expand transforms and `file_inject`), and
    a `"`, newline or carriage-return delimiter in any CSV `delimiter`
    option. These used to fail at run time; a CSV source could not read a row
    after the strict-decoding fix below.
  - `database` sink `if_exists: replace` and `chroma_sink` `on_duplicate:
    skip` or `error`. None of them worked, and they were refused only once
    the sink ran. `append` and `overwrite` are now the only values.
  - `truncate`'s `strict` option, which is removed (see below).
  - OpenRouter `base_url` values with a query string or fragment.
  - A `web_scrape` `auth` setting, which previously failed every row, and a
    JSON record column without a path.
  - An empty `query_template` or `query_pattern` in retrieval transforms.
  - Multi-query LLM configs whose generated field names collide across
    queries, including the raw, `_usage` and `_model` fields. Uniqueness used
    to be checked only when a query set `structured_output_prefix`; the
    legacy precedence mode is removed.
  - LLM pool delay settings that contradict each other (minimum above
    maximum, or AIMD settings that cannot hold when `pool_size` is above 1).
  - A tracing config that sets other keys while its provider is `none` or
    omitted; those keys were previously ignored.
- **`type_coerce` is stricter.** Converting to `bool` no longer turns a blank
  or whitespace-only string into `False`; it is a `not_boolean_string` row
  error. Numeric strings with underscores or non-ASCII digits, and integers
  outside the safe range (`out_of_range`), are refused instead of converted.
- **Single-query LLM `metadata.model` is now the configured model.** The
  model the provider actually served is in `metadata.served_model`
  (`<query>_served_model` for multi-query). Readers that treated
  `metadata.model` as the served model must switch fields.
- **Some outputs and error shapes change.**
  - `batch_paired_preference` 95% intervals use Student's t at n-1 degrees
    of freedom instead of z = 1.96, so they widen for small samples (for
    n = 3, ±0.34 becomes ±0.75).
  - JSONL append in the `json` sink refuses an existing file that is not
    newline-terminated or whose lines are not JSON objects; it previously
    glued the first new record onto the last line.
  - Azure blob JSONL output now ends every record with a newline, so
    restaging a JSONL body written before this release fails closed.
  - JSON, JSONL and blob inputs nested deeper than 64 levels are now
    quarantined or routed as row errors.
  - S3 JSONL objects with an oversized line now yield the rows after it.
  - Azure and Bedrock LLM batch waits can be noticeably longer (see Plugins).
  - The `blob_too_large` reason no longer carries `body_size`, and
    `S3SinkPoisonedError` has been removed. So has
    `elspeth.contracts.errors.DuplicateDocumentError`, which only
    `on_duplicate: error` raised.
  - An undecodable UTF-16 or UTF-32 record in an Azure blob CSV or JSONL
    source, or an S3 JSONL source, is quarantined on its own, with its raw
    bytes, instead of quarantining the whole object.
  - A URL containing an ASCII control character is refused as
    `malformed_url` by every SSRF and origin check, even with no allowed
    origins configured; the origin check used to report `origin_not_allowed`.
  - The `OutputPort` protocol gains `fail_pending`; in-tree implementations
    are updated, out-of-tree ones must add it.
- **`CallVerifier` and `CallReplayer` are removed** from
  `elspeth.plugins.infrastructure.clients`. `CallModeSession.verify_call` is
  the single verify authority, and replaying an unrecorded ordered query now
  raises `AuditIntegrityError`.
- **`CallModeSession` gains `has_source_call`**, a read-only lookup used by
  Textract replay and verify. Out-of-tree session implementations must add
  it.
- **Textract retries go through the engine.** Throttled and transient
  Textract and S3 HeadBucket failures raise `PluginRetryableError` and
  consume engine retry attempts; with no retry policy they end as the
  engine's retry-exhausted row failure instead of `submit_failed` or
  `analysis_failed`. `poll_timeout` stays a row error and is non-retryable.
  SSL, proxy, response-streaming and HTTP-client botocore errors are now
  retryable transport errors instead of a permanent `botocore_error`. In
  verify mode a poll is admitted against the source job id instead of always
  being refused.
- **`aws_textract_inline_analysis` limits are capped.** `max_blocks`
  (100000), `max_result_bytes` (50 MB), `request_timeout_seconds` (120) and
  `batch_wait_timeout_seconds` (480) have ceilings, and a config above them
  is refused at load. The `batch_wait_timeout_seconds` default rises from
  420 to 480, the wait that was already in effect.
- **A per-row Textract S3 key over 1024 UTF-8 bytes** fails locally as
  `invalid_input` / `invalid_s3_key` instead of `submit_failed`.
- **`request_ssrf_safe` refuses `follow_redirects=True`** except for a
  body-less GET, raising `ValueError` before any network I/O.
- **An Azure prompt shield earns `PROMPT_SHIELD` control credit only with
  `analysis_type: both`** (explicit or as the configured default). A pipeline
  that requires a `PROMPT_SHIELD` control and uses a shield set to
  `user_prompt` or `document` alone is now refused at admission.
- **Guardrail and safety error reasons change.** AWS guardrail transforms
  report empty or over-length text as `invalid_input` (`empty_field`,
  `field_too_long`) instead of `api_call_failed`. Azure safety transforms
  stop with `retry_timeout` / `row_deadline_exceeded` once the row deadline
  has passed. Textract `blob_too_large` reports its actual size as `>max`.
  AWS guardrail transforms no longer report `guardrail_service_error`: a
  terminal failure is `malformed_response` or `service_error`, retryable
  throttling, 5xx and transport failures go to the engine retry policy
  (`transient_error_no_retry` without one), and a row can end as
  `row_deadline_exceeded` or `shutdown_requested`.
- **A Bedrock guardrail ARN that contradicts `region` is refused.**
  `aws_bedrock_prompt_shield` and `aws_bedrock_content_safety` configs whose
  guardrail ARN names another region or a non-`aws` partition now fail
  config validation with `PluginConfigError`, as the operator profile
  already did.
- **A mistyped landscape export sink is refused for every run.** A `FRESH`
  run now refuses a `landscape.export` sink name that is not in `sinks`, as
  some run purposes already did, and `${VAR}` references in
  `landscape.export` are expanded before that check.
- **`truncate` 2.0.0 requires every configured field to be a string the row
  carries.** A configured field missing from a row now fails the row with
  `missing_field` through `on_error`; it used to be skipped unless `strict`
  was set, and `strict` is gone. `fields` keys must be the normalised names
  rows carry (`notes`, not `Notes`): a header spelling is refused at build,
  or routed per row as `declared_field_is_header_spelling` when the upstream
  cannot prove it. A producer whose schema types a truncated field as `int`,
  `float` or `bool` is refused at build instead of failing every row. Remove
  `strict` from configs, and re-inspect Web Composer graphs that set it.
- **Twelve more transforms declare the row fields they read as strings**, and
  move to `plugin_version` 2.0.0: `line_explode`, `blob_fetch` (`url_field`),
  `blob_csv_expand`, `blob_json_expand`, `blob_text_expand`, `pdf_rasterize`,
  `report_assemble`, `web_scrape` (row URL, query and header fields), both
  Textract transforms, and `rag_retrieval` and `azure_ai_search` (the query
  field, when no template is set). A producer that types one of those fields
  as `int`, `float` or `bool` is refused at build instead of failing every
  row. `line_explode`, `blob_csv_expand` and `blob_json_expand` read and
  remove the field under the name rows carry, so configs that named it by a
  header spelling need the normalised name.
- **An aggregation `trigger.count` above 4096 is refused** for
  `batch_outlier_annotator`, `batch_rank`, `batch_paired_preference` and
  `batch_drift_compare`, at pipeline build and in the Web Composer. Such a
  pipeline used to fail every full batch with `batch_too_large`. Lower the
  count. An end-of-source or timeout flush over the cap is still refused when
  it runs. `TransformProtocol` and `BatchTransformProtocol` gain
  `max_batch_rows`; out-of-tree implementations that do not derive from
  `BaseTransform` must add it.
- **`batch_drift_compare` `chi_square_statistic` values change.** It is now
  Pearson's chi-square test of homogeneity over every category seen in either
  cohort, so categories absent from the baseline count toward it. Re-derive
  any threshold set on the old values; the field name and type are
  unchanged.
- **Dataverse throttling waits instead of failing.** A retryable 429 or 503
  now waits and re-sends, up to 300 s of throttle waits per request; a 429
  whose `Retry-After` exceeds 60 s still fails immediately. The source
  records one extra ERROR call per waited-out throttle, so call indexes for
  that page shift, and sink commit evidence may carry `throttle_wait_ms`.
- **`web_scrape` auth is stricter.** An `api_key` `header_name` of
  `Keep-Alive`, `Proxy-Authenticate`, `Proxy-Connection`, `Forwarded` or
  `X-Forwarded-*` now fails config validation, and a basic secret without
  `:` raises `ValueError` (without echoing the secret) when the header is
  built.
- **`web_scrape` JSON records skip nulls.** `first` returns the first
  non-null value, `one` counts only non-null values and `all` omits nulls; an
  all-null array gives `None` for `first` and `one` and `[]` for `all`, and
  provenance `selected_count` counts only non-null values. A required column
  with only nulls still fails. Pages that used to fail now extract.
- **Every `web_scrape` `fingerprint_mode: full` value changes.** The `full`
  fingerprint now covers each fetched page's HTTP status, final URL,
  Content-Type and body hash as well as the content, so the first run after
  the upgrade reports every page as changed. `content` fingerprints are
  unchanged.
- **HTTP timeouts are now a total per request.** For `web_scrape`,
  `blob_fetch`, the OpenRouter and gateway LLM transforms and sources, the
  Azure content safety, prompt shield, AI Search, Document Intelligence and
  Content Understanding transforms, Power Automate and the Dataverse client,
  the configured timeout bounds the whole request, redirects included, where
  it used to bound each network operation. Slow but steady responses that
  used to finish can now time out; raise the timeout for large or slow
  responses. A rate-limiter wait has its own bound of the same length and,
  when exceeded, is recorded as a refusal with no request sent. A
  `web_scrape` page cut off by the pagination time budget returns
  `pagination_limit_exceeded` instead of a retryable timeout.
- **LLM runs that recorded an empty completion cannot be replayed.** Replay
  refuses a SUCCESS call record with empty or whitespace-only content, and a
  null-content `ContentPolicyError` record that carries a response; re-run
  such runs live. An empty completion now raises `FilteredCompletionError`
  (a `ContentPolicyError`), `EmptyCompletionError` or, for tool calls,
  `UnsupportedResponseError` on every provider, so Gateway and Bedrock empty
  replies are no longer always content-policy errors.
- **A leading UTF-8 byte-order mark is no longer data.** Every source and
  CSV, JSON, text, S3 and Azure blob source, and every blob expand transform,
  reading `utf-8` consumes it, so it no longer prefixes the first value or
  header.
- **Power Automate archived SAS VERIFY** without `ELSPETH_FINGERPRINT_KEY`
  fails with `fingerprint_key_required`, still before DNS and preflight.
- **PDF runs recorded before this release cannot be replayed or verified.**
  The `pdf_rasterize` render request format is now `pdf_rasterize/v2`; replay
  or verify of a run recorded as `pdf_rasterize/v1` fails closed with
  `AuditIntegrityError` naming the retired format, in both the replay payload
  preload and receipt restore. Live runs are unaffected.
- **`elspeth.plugins.transforms.llm.validation` loses public names.**
  `validate_json_object_response` and its result types are removed, and
  `get_llm_audit_fields()` returns one more name (`_parts_hash`). Landscape
  `too_many_images` reason text changes.
- **`batch_threshold_summary` refuses a non-numeric threshold.** A
  `value: true`/`false` or a quoted number now fails at config load; it used
  to be coerced to 1.0, 0.0 or the number. `batch_top_k` `wrong_type`
  `expected` text changes, and batches with Decimal or datetime values, or
  extreme opposite-sign values in `batch_distribution_profile`, now succeed
  where they used to fail.
- **Bedrock guardrails validate the whole row first.** A row with any invalid
  field fails with the same payload and makes no Bedrock call, so earlier
  fields leave no billed call, call record or telemetry, and a validation
  error now precedes a shutdown or deadline result. Guardrail profile aliases
  of 65 or more characters fail at web config load, naming `alias`.
- **Textract query text and aliases** containing non-ASCII whitespace are
  rejected at config load; the provider already rejected them per row. A
  provider message mentioning `max_blocks` or `max_result_bytes` is now
  recorded as `malformed_response`.
- **Template errors on row data are value-free.** A template render failure
  whose context carries a row now reports the exception class only; error
  text that used to quote row values no longer does.
- **S3 and audit export changes.** An `aws_s3` source body with a
  non-callable `read` fails as `InvalidS3Body`. An `aws_s3` sink with
  `overwrite: true` can now replace an existing object whose checksum is a
  multipart SHA-256 composite, which used to be refused as malformed. Audit
  export preflight now fails when its scratch probe cannot be removed, and
  reconcile evidence values for the staging state change.
- **A missing core dependency stops plugin discovery.** Only `jinja2` is
  treated as optional; a missing `chromadb`, `bs4` or `html2text` now raises
  instead of silently dropping plugins from the catalog.
- **CI runs one Python 3.14 lane**, which is the coverage lane. Required
  status-check names change with it, for example
  `Test (Python 3.14, shard N)` and `Timing-sensitive tests (Python 3.14)`,
  and the repository ruleset must be updated to match.

Schema and stored data:

- No schema epoch changed and no stored data is migrated, reset or rewritten.
  Session epoch 78 and Landscape epoch 50 are unchanged from the previous
  release; this release adds no schema-epoch cutover. Existing 0.8.13 session
  and Landscape stores need no action beyond the drain above, and the 0.8.10
  cutover guidance below continues to apply to older stores. This authorizes
  no migration, reset, restamping or downgrade.

### Engine and runtime

- **Behaviour under Python 3.14 matches 3.13.** Strict JSON parsing bounds
  nesting explicitly, the runtime-validation manifest again records helper
  dependencies, and runtime preflight keeps reporting an abandoned task
  failure by class only. asyncio diagnostics that carry an exception are
  logged as `asyncio_unhandled_exception` with the exception class and code
  location only.

### Plugins

- This release carries a broad round of plugin fixes across sources,
  transforms, sinks and retrieval; the ones that change behaviour are listed
  in the upgrade notes above. New: the `azure_content_understanding`
  transform, the `azure_document_intelligence` outputs `fields_field` and
  `metadata_field`, and the `json_explode` option `index_field` (default
  `item_index`). The CSV source decodes the file strictly in binary. The LLM
  transform keeps the one-hour batch-wait default as a floor for a row's
  result, and the Azure and Bedrock batch wait covers the whole batch: the
  budget plus queries × request timeout plus 30 seconds.
- Examples: the `multi_worker`, `multi_worker_showcase` and `join_refused`
  launchers require the `sqlite3` command-line tool and exit 2 with a clear
  message when it is missing.

### Web Composer

- A reply the completion review withholds is shown as a system notice, and the
  withheld text never re-enters the conversation history sent to the model.
- Credential-shaped model reasoning is dropped and recorded as a value-free
  withhold instead of failing the turn. Stored provider-error text is scrubbed
  with the shared credential patterns; existing rows are not rewritten. Redis,
  AMQP and raw-slash URL passwords are not recognised by the shared detector
  and remain a gap.
- The version menu shows the newest 50 versions and marks validated
  milestones. `diff_pipeline` compares against the last validated state
  (`baseline_kind: last_validated`, or `request_start` when there is none).
- A reviewed interpretation slot that a per-query template bypasses is refused
  at staging with the validation code `vague_term_query_override`.
- `batch_stats`, `batch_replicate` and `batch_experiment_compare` are
  available on every install and no longer depend on an operator allowlist.
- The tutorial's Build step is script-only: after the brief is sent, the
  learner can take only the card decisions the script needs.
- A forked session's copy of a model-written file stays model-written (#365).
  Fork copies made before this fix stay VERBATIM; they are not rewritten.
- The skill text change moves `composer_skill_hash`.

### Sharing

- Cancelling a shared-pipeline import or a library fork no longer leaves an
  empty session; the session is archived on cancellation.
- Share tokens are decoded strictly. Every token issued before this release
  still verifies.
- **`elspeth purge` can no longer delete a live share's data.** Shares now
  have their own store at `<payload base>/shares`, on the same mounted volume
  with no new setting. Links created before this release keep working (reads
  fall back to the parent store), but their data stays where it is and remains
  purge-exposed; there is no migration. Never point `purge --payload-dir` at
  `shares/`.
- Copying a share link again keeps its original expiry, shortened if the
  deployment maximum has since been lowered. Once that expiry has passed, the
  request returns 409 `share_link_expired`; share for review again to create a
  new link.
- Library payloads have their own store at `<payload base>/library`. A missing
  payload is reported as `library_payload_unavailable` (republish); see the
  upgrade note above.

### Known limits

- In pooled LLM mode, time a row spends queueing is still unbounded.
- `chromadb` 1.5.5 carries four advisories with no fixed release
  (CVE-2026-45829, CVE-2026-45830, CVE-2026-45831, CVE-2026-45833). All four
  are in the Chroma server, which the image never runs. A separate limitation:
  in Chroma `mode: client`, ELSPETH does not pass its own embedding function,
  so `chromadb` builds the one named in the remote collection's stored
  configuration. Point client mode only at Chroma servers you trust.
- Bedrock's readiness check still requests 32 tokens, so reasoning models may
  fail it.
- Azure OpenAI and Bedrock LLM requests go through provider SDKs and still
  bound each network operation separately rather than the whole request.
- Dataverse sink errors are not yet diverted per row, and reconciliation does
  not normalise decimal or datetime values. The Dataverse 300 s throttle-wait
  budget is not configurable, and the client retries only 429 and 503.
- Textract verify mode does not yet normalise provider-generated `JobId` and
  `NextToken` values.
- An engine retry of a guardrail row re-scans, and re-bills, fields that
  already passed.
- A fork interrupted mid-copy across the upgrade fails closed on retry with a
  modality mismatch. Pipeline `llm`-node output is still recorded VERBATIM
  and has not been checked as a route to model-written prompt text.

### Publication and acceptance

Automatic image publication from main remains held. The 0.8.14 tag and
container publication follow successful required checks and the protected
merge. Operator signing, live-provider acceptance and deployment remain
separate steps.

---

## 0.8.13 - 2026-11-11

Composer context budget. Long Composer sessions grew until the server or the
model gateway rejected a request for size; the Composer now sheds older
context to fit an operator-set budget, or refuses with a named cause. The
dated entry and package version do not establish qualification, a published
tag or an image. Not run for this work: the PostgreSQL suites, a live
provider, replay of real sessions and end-to-end browser tests.

### Upgrade notes

Two configuration changes are breaking:

- **`ELSPETH_WEB__COMPOSER_CONTEXT_MAX_PROMPT_TOKENS` is required.** It has no
  default; the web server will not start without it. Set it to the
  prompt-token limit of the model gateway in front of the Composer. The
  shipped deployment examples carry `200000` as a placeholder.
- **The default of `composer_planner_max_request_bytes`
  (`ELSPETH_WEB__COMPOSER_PLANNER_MAX_REQUEST_BYTES`) is now 960 KiB** (it
  was 2 MiB), and it now also bounds the compose loop, not only the planner.
  A deployment that needs the old value must set it explicitly and raise the
  gateway's body cap to match.

Two optional settings are new: `ELSPETH_WEB__COMPOSER_CONTEXT_SHED_ABOVE`
(default `0.85`) and `ELSPETH_WEB__COMPOSER_CONTEXT_SHED_TO` (default `0.60`),
fractions of the token cap; `SHED_TO` must be below `SHED_ABOVE`.

Other things an operator or client will notice:

- A request that cannot fit is answered with HTTP 422 and
  `context_budget_exceeded` on both the compose loop and the planner. This
  replaces the generic failure previously shown when the planner's
  request-byte ceiling refused a request.
- `composer_skill_hash` changes: the composer skill gains one paragraph
  explaining the counts of omitted earlier messages.
- Composer call records gain a `context_budget` field. Older records without
  it read as "no shedding recorded".
- Existing sessions keep working. A session already over the high mark sheds on
  its next turn, with the omissions recorded.
- No schema epoch changed and no stored data is migrated, reset or rewritten.
  Session epoch 78 and Landscape epoch 50 are unchanged from the previous
  release; this release adds no schema-epoch cutover. Existing 0.8.12 session
  and Landscape stores need no action, and the 0.8.10 cutover guidance below
  continues to apply to older stores. This authorizes no migration, reset,
  restamping or downgrade.

### Composer and audit records

- **The Composer sheds context to fit an operator-set budget.** Before each
  compose-loop and planner provider call, the server removes context in a
  fixed order until the request fits the prompt-token cap and the request-byte
  ceiling: earlier tool results in the current turn, then earlier assistant
  prose, then escape-hatch transcript events, then the oldest earlier user
  requests. The system skill, catalog, tool definitions, current request,
  pipeline state and latest tool round trip are never removed. Shedding starts
  above `SHED_ABOVE` of the token cap, or over the byte ceiling, and continues
  to `SHED_TO`. Both ceilings are judged on the wire bytes of the request as
  sent.
- **A request that cannot fit is refused with a named cause**
  (`context_budget_exceeded`) before any provider call. If only the optional
  reply after staged review cards cannot fit, the turn completes with its
  staged work intact. Users are told when earlier conversation is no longer
  visible to the composer.
- **What was shed is recorded on each budgeted call** in the call record's
  `context_budget` field. A refused reply is recorded as a
  `composer_reply_stage_refusal` audit row holding sizes and fixed names only.
  Advisor and auto-title calls are not budgeted and store a null
  `context_budget`.

### Known limits

- Advisor and review calls are not yet bounded by the context budget
  (dta-au/elspeth#364). In a long session with the advisor enabled, such a
  call can still be rejected by the gateway for size; the advisor is then
  unavailable for that turn.
- Tool-call arguments and thinking blocks count toward the budget but are
  not shed. A turn whose arguments alone cannot fit is refused.
- Token counts are estimated from request bytes, not a tokenizer. The
  bytes-per-token ratio is the recorded `request_wire_bytes` over the
  reported prompt tokens of the session's newest successful budgeted call on
  the same model (failing that, on any model), clamped to 2.0-6.0. Until the
  session has such a call the ratio is 3.0, which over-estimates tokens; this
  includes the first turn of an existing session after the upgrade.
- If the provider still rejects a request for context length, it is recorded
  as before and there is no automatic retry.

### Publication and acceptance

Automatic image publication from main remains held. The 0.8.13 tag and
container publication follow successful required checks and the protected
merge. Operator signing, live-provider acceptance and deployment remain
separate steps.

---

## 0.8.12 - 2026-11-10

Composer tool remediation. Verification status is recorded in the pull
request. The dated entry and package version do not establish qualification, a
published tag or an image.

### What changed

- **Composer.** Refusals and no-ops go back to the model as tool feedback, not
  to an approval card; approval cards are created only for changes that pass
  admission. Under explicit approval, one composition proposal is pending at a
  time: a response carrying more than one mutation is refused whole
  (`approval_batch_not_atomic`), and a mutation is refused while a composition
  proposal is pending (`approval_proposal_pending`). This contains the defect
  and does not redesign it: auto-commit sessions and blob-only proposals are
  not covered. `diff_pipeline` answers in freeform sessions, transforms can be
  spliced into planner-built pipelines, and an oversized blob read is reported
  as a size refusal (`blob_content_size_limit`). Contradictory and stale
  Composer skill text was corrected in place without restructuring it.
- **Web interface.** The web interface takes the ARGOnite look in light and
  dark themes. The share dialog closes when the active session changes and
  states what a link grants. A pipeline that uses two files with the same
  content under different names or file types is no longer shared for import.
- **Plugins.** New `file_inject` transform: it writes the content of whole
  files, bound as configuration, into row fields. Editing a bound file between
  a run and its resume refuses the resume. In the Composer its content must be
  a file the user uploaded. A file the agent rewrites with `update_blob` is
  now recorded as the agent's file; files rewritten before this release keep
  their old record.
- **MCP server.** File paths authored over MCP are resolved against the
  configured data directory, and a path outside it is refused at admission.
  The installed CLI runs the standalone MCP server under a private supervisor
  that settles the child process on shutdown, failed start and parent death.
- **Landscape.** Creating Landscape tables on PostgreSQL no longer breaks a
  later SQLite initialization in the same process.
- **LLM gateway.** Thinking from an adapter that does not declare `REASONING`
  is refused as upstream-invalid on the first turn; an operator adapter with
  this defect will now fail earlier.
- **Dependencies.** The remaining Python dependency advisories are fixed:
  OpenTelemetry moves to 1.45.2 with the Prometheus exporter at 0.66b1,
  soupsieve to 4.0, Langfuse from SDK 3 to 5.2 and Azure Monitor to
  1.8.12 / b59. The OpenTelemetry SDK and exporter versions are exact pins;
  installs must use the updated lock rather than upgrading the telemetry SDK
  independently.

### Upgrade notes

- Langfuse tracing now requires Langfuse Cloud or a self-hosted server at
  version 4.59.0 or newer; Langfuse SDK 5 no longer supports self-hosted v3 or
  older v4 servers. Upgrade an older server before upgrading ELSPETH. The
  configuration field names remain unchanged. See the
  [Langfuse SDK upgrade guide](https://langfuse.com/docs/observability/sdk/upgrade-path/python-v4-to-v5).
- An MCP client that authors a file path outside the configured data
  directory is now refused. Move the file under the data directory or change
  the configured root.
- A pending approval for a change that is now known to be refused or to be a
  no-op settles as terminal instead of remaining pending.
- Under explicit approval a model response with several mutations is refused
  and the model is asked to send one. Sessions that relied on several
  proposals being staged from one response will see one proposal per turn.
- New refusal codes a client may receive: `approval_batch_not_atomic`,
  `approval_proposal_pending`, `blob_content_size_limit`,
  `proposal_blob_reference_malformed`.
- No schema epoch changed. Existing session and Landscape stores load
  unchanged. Session epoch 78 and Landscape epoch 50 are unchanged from the
  previous release; this release adds no schema-epoch
  cutover. Existing 0.8.10 session and Landscape stores need no action, and
  the 0.8.10 cutover guidance below continues to apply to older stores. This
  authorizes no migration, reset, restamping or downgrade.

### Publication and acceptance

Automatic image publication from main remains held. The 0.8.12 tag and
container publication follow successful required checks and the protected
merge. Operator signing, live-provider acceptance and deployment remain
separate steps.

---

## 0.8.11 - 2026-11-10

This section records changes on the 0.8.11 candidate. It does not establish
qualification, a published tag or an image.

- **A shared link can let recipients import a copy, files included.** The
  "Share inspect link" dialog offers "Let recipients import a copy" (off by
  default) and a link lifespan. The deployment's
  `shareable_link_lifetime_seconds` is now the maximum: a longer lifespan sent
  to the server is refused with 422. Links minted before this release, and
  links without the opt-in, stay view-only (403 on import). Secrets never
  travel. Only files the user uploaded can be shared for import.
- **Shared, published and exported graphs drop the whole uploaded-file
  reference.** A transform's uploaded-file reference and a `blob_rows`
  source's file entries are removed whole and named in the export's redaction
  account; YAML import refuses a leftover fragment with guidance to re-attach
  the file. `POST /api/sessions/{id}/state/yaml` accepts
  `inline_blob_bindings` and `source_blob_rows` to re-attach files, and
  `sink_path_bindings` to re-base sink paths; sink paths are not exported and
  must be set after import.
- **Known cost: share snapshots and frozen files are not reclaimed.** Every
  share, and every file frozen into an import link, stays on disk after the
  link expires. Reclamation is tracked in
  [#356](https://github.com/dta-au/elspeth/issues/356).
- **Accepted gaps in import.** A process that dies mid-import can leave a
  half-built "Copy of …" session for the recipient to delete, and a deliberate
  retry after a network failure can create a second copy.
- **The LLM gateway carries thinking blocks through tool loops.** Assistant
  messages accept `thinking_blocks`, and thinking an adapter reports is
  returned on the response message in the same shape. Replayed thinking to an
  adapter without the `reasoning` capability is refused with
  `capability_unsupported`. The reference image's `adapter-fingerprint` label
  changes accordingly.

## 0.8.10 - 2026-11-09

This entry records the Composer performance remediation and the fixes landed
with it on the 0.8.10 candidate. The dated entry and package version do not
establish qualification, a published tag or an image.

### Upgrade notes

0.8.10 changes neither schema epoch, so the 0.8.9 cutover guidance continues to
apply unchanged. Session epoch advances from 77 to 78;
Landscape advances from epoch 49 to 50. The combined package retains committed
graph-review authority over immutable graph snapshots and adds durable quota
custody, aggregate container storage, rate-limit policy binding and run
provider-attempt evidence.
Preserve epoch-75 stores, both distinct epoch-76 predecessors, epoch-77 session
stores and epoch-49 Landscape stores with compatible prior application access;
configure an explicitly new epoch-78 target and an explicitly new epoch-50
Landscape target. An existing epoch-78 session store and epoch-50 Landscape
store qualified for 0.8.9 need no action. Older readers ignore those completion
blockers or cannot admit the new quota shape. This authorizes no migration,
reset, restamping or downgrade. Drain and isolate old/new deployments; they
cannot share session stores or replicas.

- Remove any `none` value from the three composer reasoning-effort settings
  before upgrading; startup refuses it.
- A derived gateway adapter must declare `reasoning` (and translate the hint)
  to serve ELSPETH's composer. Re-run the conformance kit against the derived
  image.
- Behind a chat-completions-only gateway, do not give the composer or advisor a
  GPT-5.4+-style model alias: with tools and the hint, LiteLLM bridges such
  names to `/v1/responses`, which the gateway does not serve, and the request
  fails.
- Some models accept a temperature only with reasoning disabled (for example
  OpenAI GPT-5.1/5.2). On those routes leave `ELSPETH_WEB__COMPOSER_TEMPERATURE`
  unset.
- `deploy/compose` and `deploy/linux-systemd` boot on the `gpt-5.5` default,
  which is now hinted at the code defaults (`low` discovery, `high` candidate,
  `medium` advisor). No latency measurements exist for those surfaces yet.
- Operators who relied on an editable checkout's `.env` being loaded from
  another working directory must now start from that directory or pass
  `--env-file`.

### What changed

- **Composer and advisor must be reasoning models.** Every composer-plane
  request (compose loop, planner, escape hatch and advisor) carries a
  reasoning-effort hint, and a model, provider or gateway that cannot honour
  the hint refuses the request instead of running it unhinted.
  `ELSPETH_WEB__COMPOSER_DISCOVERY_REASONING_EFFORT`,
  `ELSPETH_WEB__COMPOSER_CANDIDATE_REASONING_EFFORT` and
  `ELSPETH_WEB__COMPOSER_ADVISOR_REASONING_EFFORT` accept `low`, `medium` or
  `high`; `none` is refused at startup.
- **LLM gateway.** The inbound Chat Completions subset accepts
  `reasoning_effort` (`low`, `medium` or `high`). A request carrying the hint
  to an adapter that does not declare the new `reasoning` capability is
  refused with `capability_unsupported` before any upstream call. The
  reference image's `adapter-fingerprint` label changes accordingly.
- **Composer performance remediation.** Proposals, the `set_pipeline` schema
  and fixed tool definitions are verified once; plugin summaries, proposal
  lists and review cards read once per request; advisory validation shares a
  brief memo that durable review records never read; and operation streams
  authorize on one connection. Every composer LLM call record carries request
  byte sizes per component. Approval binding shares the cached runtime
  manifest with run start, and the transform executor reads the recorded
  input hash. Draft hashes, canonical pipelines and recorded hashes are
  byte-identical.
- **The frontend holds Run while work settles.** Run and Retry are held, with
  a short status line, while a compose turn, a proposal decision, a resolve or
  validation is still in flight.
- **`.env` discovery follows the working directory.** Discovery now starts
  from the current working directory, as documented. `--env-file` and
  `--no-dotenv` are unchanged.
- **Dependencies.** Security updates move filelock to 4.2.1, litellm to
  1.102.2, oauthlib to 4.0.1 and virtualenv to 21.14.5; the remaining
  OpenTelemetry and virtualenv advisories are resolved in 0.8.12.

### Publication and acceptance

These notes describe the 0.8.10 source package. Final-head CI and the protected
merge remain required; this entry does not establish a published tag or image.
Automatic image publication from main remains held. The 0.8.10 tag and container
publication follow successful required checks and the protected merge.
Operator signing, live-provider acceptance and deployment remain separate steps.

## 0.8.9 - 2026-10-21

This release combines the Composer work developed under 0.8.7, Azure Container
Apps work developed under 0.8.8, and engine and runtime improvements developed
under 0.8.9.

### Upgrade notes

Session epoch advances from 77 to 78; Landscape advances from epoch 49 to 50.
The combined package retains committed graph-review authority over immutable graph snapshots
and adds durable quota custody, aggregate container storage, rate-limit policy
binding and run provider-attempt evidence. Preserve epoch-75 stores, both distinct epoch-76
predecessors, epoch-77 session stores and epoch-49 Landscape stores with compatible
prior application access; configure an explicitly new epoch-78 target and an
explicitly new epoch-50 Landscape target. Older readers ignore those completion
blockers or cannot admit the new quota shape. This authorizes no migration,
reset, restamping or downgrade. Drain and isolate old/new deployments; they
cannot share session stores or replicas.

### Changes that need action

- **Quota API quantities are decimal strings** over the positive
  signed-64-bit range; request bodies still accept exact JSON integers through
  `2**53-1`, while larger values require strings. API consumers must adapt
  response parsing.
- **Forwarded client addresses are trusted only from explicit numeric
  `trusted_proxy_hosts`;** the default trusts no forwarding headers. Proxy
  deployments must configure their actual connecting peers. The Compose
  host-nginx bundle binds port 8451 to loopback and supplies its bridge
  gateway explicitly; existing networks need recreation to change their IPAM
  settings, and named data volumes must be preserved.
- **Shared request limits bind their durable policy.** A replica with a
  different configured cap refuses admission while the shared bucket remains
  active; configuration changes take effect after its expiry.
- **Web execution refuses local SQLite database sinks and persistent Chroma
  sinks, retrieval and collection probes,** because their library-owned files
  cannot obey byte reservations. Existing graphs using those modes must
  change; standalone CLI plugin behavior is unchanged.
- **Azure Container Apps enforces authenticated PostgreSQL TLS settings.**
  Startup and deployment doctor require one explicit `sslmode=verify-full` and
  one `sslrootcert`, either `system` or an absolute CA-file path. Existing
  insecure ACA configurations must be corrected before using this version.
- **Composer and advisor protection uses Azure Prompt Shields.** Each role has
  an independent Azure AI Content Safety configuration. Missing configuration,
  blocked input or unavailable inspection refuses dispatch. Unsupported
  authoring input returns `prompt_guard_unsupported_input` with status 422;
  guard service failures retain status 503.
- **Exported row-call and operation-call records add nullable
  `returned_model`;** consumers enforcing a closed export shape must admit
  this field.
- **Advisor checkpoint budgeting relaxes the previous input cost bound;**
  calls may cost more or take longer.
- **`_sync_list_blobs` is no longer re-exported** by
  `elspeth.web.composer.tools`; code using the private facade path must update
  its import.

### What else changed

- **CSV sink retention.** Opt-in `require_all_rows`, `include_audit_context`,
  `include_error_reason` and `include_disposition_reason` let a CSV sink
  require retention and carry verified audit context; these options require a
  supporting runtime beginning with 0.8.9. See
  [CSV required-row retention](docs/runbooks/csv-required-row-retention.md).
- **LLM transforms.** Output fields can explicitly admit null
  (`nullable: true`), named `input_checks` and `result_checks` run before and
  after model requests, and multi-query structured outputs can use an explicit
  `structured_output_prefix`.
- **New `batch_duplicate_annotator`** and the expression helpers
  `starts_with`, `word_count` and `decimal_within`.
- **Landscape retains provider-attempt and returned-model evidence,** and
  configured container quotas are provisioned before serving.
- **Composer correctness and recovery.** Provider request rejections retain
  safe, actionable reasons; the planner can read a complete authorized
  attachment with `read_attachment`; native thinking survives tool
  continuations intact; and advisor reviews receive the complete available
  visible conversation evidence.
- **Azure Container Apps.** First-install instructions can be rehearsed
  offline. Offline rehearsal does not establish cloud deployment, guard health
  or provider access.

### Publication and acceptance

These notes describe the 0.8.9 source package. Final-head CI and the protected
merge remain required; this entry does not establish a published tag or image.
Automatic image publication from main remains held. The 0.8.9 tag and container
publication follow successful required checks and the protected merge.
Operator signing, live-provider acceptance and deployment remain separate steps.

## 0.8.6 - Candidate (Composer correctness and recovery)

- **Dependent queries can run in one LLM node.** `query_input_mode: ordered`
  lets explicitly bound later queries read earlier validated outputs. It
  requires uniquely named list-form queries and `pool_size: 1`. See
  [ordered LLM queries](docs/guides/ordered-llm-queries.md).
- **Final replies use the existing bounded review.** Unadmitted prose is
  retained privately while trusted saved-progress and blocker text is shown.
  Reply admission does not clear graph, pending-review or execution blockers.
- Also in this candidate: a local failure-route visibility toggle on the
  graph, bounded blob inspection with continuation, operation outcomes that
  survive refreshes, and the [YAML guide](docs/guides/yaml-authoring.md).

Session epoch advances from 75 to 76; Landscape remains at epoch 49. Committed
graph-review facts now govern effective completion status without rewriting
immutable graph snapshots or invalidating pending proposal bases. Older readers
ignore these facts, so 0.8.5 and 0.8.6 cannot share session stores or replicas.
Preserve epoch-75 stores and their compatible prior application; configure an
explicitly new epoch-76 target for this candidate. This authorizes no migration,
reset, restamping or downgrade. Drain and isolate old/new deployments rather
than relying on compatibility keys to evict existing replicas automatically.

These notes describe source changes. Focused checks and source review do not
establish final exact-head or PostgreSQL qualification, live provider acceptance,
operator signature clearance, release tagging or deployment. Automatic image
publication from main remains held. The 0.8.6 tag and container publication follow
successful required checks and the protected merge.

## 0.8.5 - LLM compatibility and Composer recovery

- **Omitted LLM temperature uses the provider default.** Common source and
  transform configurations now omit temperature when absent or explicitly
  null. Previously, non-Azure configurations implicitly sent `0.0`. Set
  `temperature: 0.0` explicitly to retain that request where supported.
  Explicit numeric settings remain unchanged; unsupported settings are
  refused without silently stripping them or retrying with different sampling.
- Also in this release: tutorial execution uses the same execution obligation
  and lease as the normal execute route, the 1,024 character per-line caps are
  removed from interpretation and source-artifact review content, and
  shared-sink routes are easier to inspect.

Session epoch 75 and Landscape epoch 49 are unchanged. Existing unsupported
stores remain preserved and refused; this release does not authorize migration,
reset or downgrade. Ordered dependent LLM queries and the quarantine/discard
visibility toggle are separate 0.8.6 work and are not included.

## 0.8.4 - Unreleased (Restricted SQL and credential lifecycle hardening)

An unreleased source candidate. Live PostgreSQL analysis has a restricted
language and database profile (see the
[analysis guide](docs/guides/landscape-mcp-analysis.md)); logout revokes the
bearer family and password changes advance its credential generation; and
Compose separates runtime and schema ownership.

**Store compatibility.** Session epoch 75 combines authentication families and
bound tickets with graph recovery. Session epoch 72 adds durable Composer jobs
and ingress bindings in the preceding candidate. Landscape epoch 49 remains unchanged.
A Landscape database already at epoch 49 remains usable if its complete schema
matches current admission. Qualification uses explicitly new compatible stores.
Unsupported session, Landscape and local-auth stores are preserved and refused
before incompatible writes. Do not migrate, recreate, delete or restamp them.

## 0.8.3 - Unreleased (Archive recovery and Composer HTTPS progress candidate)

An unreleased source candidate. Session archive and cleanup recover on
filesystems without no-replace rename; the tracked LLM gateway accepts a
64,000-token completion allowance; the Web Composer delivers live progress
over an authenticated server-sent event subscription; and the Composer chat
drops its "Auto-apply on" chip and the "Create source" offer.

**Store compatibility.** Session epoch 74 adds immutable graph parks and
operation-bound recovery checkpoints. Session epoch 72 adds durable Composer
jobs and ingress bindings in the preceding candidate. Landscape epoch 49
remains unchanged. A Landscape database already at epoch 49 remains usable if
its complete schema matches current admission. Unsupported session, Landscape
and local-auth stores must be preserved and refused before incompatible
writes. Do not migrate, recreate, delete or restamp an existing store to
satisfy this candidate; select a separately provisioned new target.

## 0.8.2 - Unreleased (Bounded validation and release-check hardening)

An unreleased source candidate. Composer validation keeps resource use
bounded, and release checks verify eligible PR-only evidence through merged
lineage.

- **Reference joins reject expressions and values that can exhaust memory.**
  Materialized reference outputs have a 64 MiB canonical-byte limit in addition
  to the existing cell limit, and output expressions that can amplify text are
  refused. Pipelines using these patterns must reduce retained values or
  simplify their output expressions before running.
- **Runtime dependencies exclude two vulnerable versions.** The base install
  requires fsspec 2026.6.0 or newer (CVE-2026-104851). The LLM, Web UI and
  all-feature extras require multidict 6.9.1 or newer, below version 7
  (CVE-2026-104874).

**Upgrade and publication notes.** Session epoch 71 and Landscape epoch 49
are unchanged from 0.8.1; this release adds no schema-epoch cutover. Installations
still on 0.8.0 must follow the paired database recreation described in the
[0.8.1 notes](#081---2026-09-10-replica-recovery-and-deployment-hardening) and
[cutover runbook](docs/runbooks/staging-session-db-recreation.md). These notes
describe source changes, not a published image. An earlier GHCR publishing
attempt was denied with `write_package`; this candidate does not establish
registry access or publication. Confirm a published tag or digest for the
intended commit before using container installation instructions.

## 0.8.1 - 2026-09-10 (Replica recovery and deployment hardening)

Replica recovery, declared data contracts and deployment hardening.
PostgreSQL-backed replicas share Composer progress, run events, WebSocket
tickets and rate budgets, and an admitted run can recover after a replica is
lost. Transform outputs use a contract declared before the first row
(ADR-050) and a template sees only its declared fields (ADR-051). The release
also adds workflow governance (approval, review, a shared library and
per-person quotas, off by default), a standalone audit-export verifier and
the `azure_ai_search` and `batch_rank` plugins.

**Breaking pre-1.0 schema cutover:** `SESSION_SCHEMA_EPOCH` advances from 53
to 71, and Landscape `SQLITE_SCHEMA_EPOCH` advances from 38 to 49.
Session epoch 71 removes mode-specific operation state and adds mode-neutral
durable receipts for session fork and state revert. Earlier Sessions stores
must be recreated; there is no compatibility reader or in-place migration.
A Landscape store created from an earlier 0.8.1 pre-release build at epoch 46
is refused at startup; recreate it. These changes share one paired cutover;
the intermediate ACA epochs are not a separate deployment requirement.

ELSPETH does not migrate either predecessor database in place before 1.0.
Archive or export required evidence, stop the old service, recreate stale
session and Landscape stores, then install 0.8.1. Session databases below
epoch 71 (including epoch 70) and Landscape databases below epoch 49 must be
recreated together.
Startup accepts an empty database or an existing database matching the exact
current schema epoch (session 71, Landscape 49); these are not minimum versions.
Preserve `data/auth.db` and follow the account re-admission guidance in the
[session DB reset runbook](docs/runbooks/staging-session-db-recreation.md).
Do not roll older code back over the recreated databases; keep the service
drained and repair this release forward.

### Breaking and operator-visible changes

- **Pipeline operations require a live deployment-wide `user` role.** An
  authenticated active human must also hold this grant to author, execute,
  replay, cancel, or obtain progress tickets; administrator status alone does
  not grant workload access. Grant the appropriate workload role when
  admitting users. See the [identity guide](docs/guides/identity-providers.md).
- **Transform outputs declare, sources infer-and-lock (ADR-050).** Recorded
  transform output contracts and dependent contract/prompt hashes change.
  Resuming an older run fails with `FrameworkBugError` at the first node whose
  recorded type differs. There is no compatibility shim.
- **Azure AI Search retrieval is its own transform (breaking).** The
  `azure_search` provider is removed from `rag_retrieval`, which now serves
  Chroma only: YAML that used `provider: azure_search` must move to the new
  `azure_ai_search` plugin, and `managed_identity_client_id` is now
  `client_id`. Web-authored pipelines reach a search service only through an
  operator profile declared in the new `ELSPETH_WEB__AZURE_SEARCH_PROFILES`
  setting, whose `indexes` pin is mandatory (`"any"` is the explicit opt-out).
  See the
  [environment reference](docs/reference/environment-variables.md#azure-ai-search).
- **Enabled audit exports must state `signing_mode`;** deployments can set
  `authentication_policy: required` to reject unsigned export configuration.
  `elspeth audit-export verify` independently re-derives signed JSON exports
  and portable CSV bundles and refuses unsigned evidence by default.
- **Composer LLM steps always carry both prompts.** Composer validation
  rejects an `llm` node without a `system_prompt`
  (`llm_system_prompt_missing`) or without a user prompt
  (`llm_user_prompt_missing`). Existing Composer sessions whose LLM step has
  no system prompt now fail validation. YAML pipelines are unaffected.
- **Azure reasoning deployments.** Set `temperature: null` on LLM nodes using
  those deployments so Azure does not reject their row calls.
- **New settings.** `ELSPETH_WEB__USER_SECRETS_ENABLED=false` disables
  user-scoped secrets end to end. `ELSPETH_WEB__EXECUTION_RATE_LIMIT` controls
  the external-call rate for web-executed pipelines; the default remains 60
  calls per minute per service. The default `server_secret_allowlist` gains
  `AWS_BEARER_TOKEN_BEDROCK`, `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY` and
  `AWS_SESSION_TOKEN`.
- **Finite file sources can opt into recovery from sealed input.** Set
  `snapshot_for_resume: true` on a single `csv` or `json` source before the
  original live run. See the
  [resume runbook](docs/runbooks/resume-failed-run.md).
- **The "Save for review" gesture is renamed "Share inspect link".** Only the
  visible name changes.
- **Web fetches refuse more address ranges by default,** including the IPv6
  unspecified address and IPv4-embedding and special-purpose ranges.
- **Failure handling.** A failed coalesce group no longer ends a healthy run
  with exit 4, and `union_collision_policy: fail` no longer ends the run on a
  collision. Failure reasons identify the check without copying row values.
- **Known limit: one local-file sink write of more than about 12,600 rows
  still stops the run.** The json, csv, text and document sinks record every
  row's ordinal in the write's recovery evidence, which is capped at 64 KiB.

### Configuration changes to check before upgrading

These checks have no compatibility path or deprecation window. Some previously
delivered rows; others failed later, left undecided tokens, or recorded false
contracts.

| Configuration | Required action or new behavior |
| --- | --- |
| Header-spelled declarations, options, or targets | Use the final field name carried by the row. Proven aliases are refused at validation; unproven aliases route rows or fail the sink. Do not re-create an alias while its renamed field remains present. Genuine literal renames such as `{Name: Name}` remain supported. |
| Undeclared template reads or tests | Declare the fields in `required_input_fields`; RAG also declares `query_field`. Static refusals and render failures enforce the same projection. A field-scoped prompt shield requires a provable list; otherwise use `fields: all`. |
| Computed template keys, including `row.source_row[k]` | These require the explicit whole-row opt-out `required_input_fields: []`. |
| Row object methods, reserved attributes, or calls on row data | Use filters, `dict(row)`, or item access for reserved-name columns. `[]` does not enable row object methods or calls on row data. |
| Whole-row single-query prompt with no declaration | Add an appropriate declaration. Omitted declarations expose no fields. |
| Multi-query variables named `source_row` or a mapping method | Rename the variable to avoid ambiguity with the query mapping API. |
| Batch `output_mode: passthrough` without the one-row-per-input capability | Use `output_mode: transform` or an eligible plugin such as `batch_rank`. Incidental one-to-one output from `batch_replicate` or `batch_outlier_annotator` does not qualify. |
| Unknown template filters/tests or invalid `truncate` literals/arguments | Correct them before validation, including conditional and dynamically named filter/test forms. Overflowing numeric literals are refused. Row-dependent checks remain per-row. |
| LLM schema types incompatible with bound outputs | Match the bound output type; usage mappings/null require `any`. A downstream consumer of a `number` output must use `float`, not `int`, including integral answers. |
| Created-field declaration incompatible with its emitted value | Correct the declaration or value. For example, `json_explode` declaring `page: int` routes a string element instead of recording it as an integer. |
| Expression that can return a set | Use a list. Set membership and `len({...})` remain valid when the set is consumed in place. Previously, reference joins could emit unordered lists while value transforms crashed. |
| Union coalesce with certainly incompatible branch types | Declare compatible types on every branch or use distinct field names; validation reports `coalesce_union_type_incompatible`. |
| `union_collision_policy: fail` with a certain collision | Choose `first_wins`, `last_wins`, `merge: nested`, or `select`. Data-dependent collisions fail the group and let the run continue. |
| `field_mapper` with `strict` | Remove the option; either value previously changed nothing. Every mapping source is required, and missing unproven fields route through `on_error` as `missing_field`. |
| CSV wider than 1,024 columns under an observed/flexible schema | Use `mode: fixed` and declare every column. Header read now refuses unsupported inference before abandoning quarantined rows. |

---

## 0.8.0 - 2026-09-07 (Unified lineage and production hardening)

0.8.0 unifies ELSPETH's group-lineage and settlement model while carrying
forward the production-path hardening prepared after 0.7.1. It adds
scope-bound collectors, first-class document and multimodal primitives,
stronger Composer data contracts and reader-focused review surfaces, a
contributor-focused repository and Composer training package, and critical
security and recovery fixes.

**Breaking pre-1.0 schema cutover:** `SESSION_SCHEMA_EPOCH` advances from 35
to 53. Epoch 36 adds retryable blob-deletion cleanup; later epochs add the
multi-replica coordination substrate, the pluggable-SSO identity substrate
and shareable blob-read admissions. Some of the coordination tables (run-start
permits, cross-replica websocket tickets, rate-limit state and bounded cleanup
claims) are schema only: no production writer exists yet.
Landscape `SQLITE_SCHEMA_EPOCH` advances from 29 to 38. Epochs 34 and 35 make
lineage frames and paths the sole lineage truth, and epoch 38 gives
`scheduler_events` an auto-incrementing `seq` primary key that is the
authoritative replay order.

ELSPETH does not migrate either predecessor database in place before 1.0.
Archive or export required evidence, stop the old service, recreate stale
session and Landscape stores, then install 0.8.0. A Landscape database below
epoch 38 is not current for 0.8.0 and must be recreated. Do not roll older code back over
the recreated databases; keep the service drained and repair this release
forward.

**Breaking operator setting rename:** `ELSPETH_WEB__TUTORIAL_LLM_PROFILE`
becomes `ELSPETH_WEB__DEFAULT_LLM_PROFILE`, and `WebSettings.tutorial_llm_profile`
becomes `default_llm_profile`. The setting never designated a tutorial-owned
profile; it names the deployment's standard profile, which the first-run
tutorial happens to use. There is no compatibility alias, so any deployment
setting the old variable must change its environment before upgrading, and the
protected AWS acceptance env-var contract moves with it or the scenario binding
hash no longer matches the deployed task definition. Leaving
`default_llm_profile` unset is a supported degraded-readiness state — ordinary
pipelines and explicit profile authoring remain available while the first-run
tutorial reports that no standard profile is configured — but a default that
names an unconfigured profile is rejected at startup.

**Breaking API rename:** `WebLLMProfileSettings` becomes `LLMProfileSettings`
and `RuntimeWebLLMProfile` becomes `RuntimeLLMProfile`, with the alias and
secret-reference regexes promoted to public `PROFILE_ALIAS_PATTERN` and
`SECRET_REF_PATTERN`. No compatibility aliases or re-exports remain.

### Removed or changed behaviour

- **Bearer tokens from the legacy `oidc` and `entra` providers are held to the
  same envelope as an ID token:** `exp`, `iat`, `iss`, `sub` and `aud` are all
  required, with a 60-second clock-skew allowance, so a provider that omits
  `iat` or `sub` from its access tokens is refused where it was accepted
  before. The header-driven bearer decoder is removed.
- **The Cognito access-token mode (`oidc_audience_claim="client_id"`) is
  removed and refused at startup;** Cognito registers as a confidential client
  through the SSO profile.
- **Composer pipeline recipes are removed:** the `list_recipes` and
  `apply_pipeline_recipe` tools and the five bundled recipe templates.
  Pipeline structure is authored by the planner through `set_pipeline` and the
  graph-mutation tools.
- **Web Textract authoring uses operator document profiles (ADR-036).** Web
  deployments grant document locations through the operator-declared
  `aws_textract_profiles` settings section. CLI/YAML `bucket_field` pipelines
  are unchanged.

### Major changes

- **Deployment profiles.** The release adds Docker Compose/PostgreSQL and
  native Linux systemd bundles, retains the AWS ECS acceptance controller, and
  adds a provider-neutral `elspeth doctor` for deployment readiness checks. A
  new AWS stack comes from the tracked AWS ECS Terraform cold-install package;
  the Azure Container Apps Bicep bundle ships in
  `deploy/azure-container-apps/`.
- **One durable lineage model.** Forks, expansions and barriers share typed
  lineage-frame paths, and new `scopes:` and `collectors:` configuration
  closes expansion groups under explicit `require_all` or `best_effort`
  policy. Correlated `row_union` barriers are first-class Composer topology.
- **Document and multimodal transforms.** `pdf_rasterize`, `blob_json_expand`,
  `blob_text_expand` and `reference_join` are added, and LLM sources and
  transforms support typed structured output.
- **Pluggable single sign-on and one identity substrate.** Every login, local
  or SSO, resolves to one `identities` row that carries admission and quota.
- **Landscape coordination.** Custody, liveness and takeover decisions read
  the Landscape database's clock (ADR-047). A Landscape mutation carries the
  authority it is written under (ADR-048): the run-lifecycle, sink-effect,
  checkpoint and audit-export verbs take a required `CoordinationToken`. This
  model is not complete in 0.8.0: the data-flow, execution and scheduler
  repository families still write under a plain run id, and completion is
  targeted for 0.8.1.
- **Critical fixes** include: blob deletion cleanup remains retryable after
  metadata commit, every token reaches a lifecycle answer when a run dies
  (ADR-038), and generated multiline text is no longer silently discarded
  (ADR-039).

---

## 0.7.1 - 2026-07-23 (Recoverable effects and Composer proposal-validation coverage)

0.7.1 makes both pipeline publication and web authoring recoverable. It adds a
durable external-effect protocol for built-in sinks and audit exports, closes
the largest guided/freeform Composer capability gaps for complex DAGs, and adds
the supported AWS ECS deployment profile. The notes below intentionally cover
only release-level changes and critical correctness or security fixes.

**Breaking pre-1.0 schema cutover:** `SESSION_SCHEMA_EPOCH` advances from 26
to 35, guided checkpoints advance from schema 7 to 10, and Landscape
`SQLITE_SCHEMA_EPOCH` advances from 22 to 29. ELSPETH does not migrate either
predecessor database in place before 1.0. Archive or export required evidence,
stop the old service, recreate stale session and Landscape stores, then install
0.7.1. Do not roll older code back over the recreated databases; keep the
service drained and repair this release forward.

- **Durable, replay-safe external effects.** Built-in file, object, database,
  Dataverse, and Chroma sinks reserve and persist an immutable publication
  plan before external publication, fence the active worker, and reconcile
  uncertain outcomes before retrying. Audit exports use the same effect
  coordinator. Operators resume a recovered export with
  `elspeth export-resume <run-id> --execute`; see the
  [sink-effect recovery runbook](docs/runbooks/sink-effect-recovery.md).
- **Shared Composer proposal and validation contract.** Guided-staged
  authoring covers seven of nine maintained parity fixtures through the
  shared proposal and validation contract used by freeform and guided-full
  authoring.
- **Supported AWS ECS runtime profile.** See the
  [AWS ECS deployment runbook](docs/runbooks/aws-ecs-deployment.md).
- Also: durable Composer operations, a principal-bound web plugin policy, and
  first-class structural queues and text source and sink endpoints.

## 0.7.0 - 2026-07-09 (LLM-primary guided pipeline creation)

Guided pipeline creation becomes LLM-primary: each stage of a pipeline
(source, sink, transforms, then the final wiring) is driven by a language
model, and the flow ends at a wiring stage gated by an advisor sign-off. The
untagged 0.6.1 maintenance line is folded into this release.

- **The web session database and Landscape audit database both reset on
  upgrade.** `SESSION_SCHEMA_EPOCH` advances to 26 and `SQLITE_SCHEMA_EPOCH`
  advances to 22. Before first start on 0.7.0, stop the service, archive and
  remove `data/sessions.db` plus sidecars and the configured Landscape audit
  DB plus sidecars, then restart so both schemas are recreated. `data/auth.db`
  is separate, so local user accounts survive.
- **Ship a frontend dist rebuilt from this release's source.** The web UI is
  served from `src/elspeth/web/frontend/dist/`, which is built out of band
  (`cd src/elspeth/web/frontend && npm run build`).
- **CLI/MCP audit database defaults consolidate under `data/`.** Ad-hoc CLI
  and MCP Landscape defaults now point at `data/audit.db` instead of the older
  `state/audit.db` path.
- **Key Vault `vault_url` is restricted to approved Azure endpoints**
  (`*.vault.azure.net`), with an optional exact-URL pin via
  `ELSPETH_KEYVAULT_ALLOWED_VAULT_URLS`.

---

## 0.6.0 - 2026-06-20 (cross-process multi-worker run coordination)

Multiple cooperating processes on one host may operate against a single run
backed by one WAL SQLite audit database: one leader and any number of
claim-only followers attached through the new `elspeth join` entry point
(ADR-030).

- The audit database schema epoch advances to 21; operators delete the prior
  database before first run on this version.
- The web session database also resets on upgrade: its schema epoch advances
  to 19 and it is not migrated in place. Before first start on 0.6.0, stop the
  service, back up and remove `data/sessions.db` (and its `-wal`/`-shm`
  sidecars), and restart. `data/auth.db` is a separate file, so local user
  accounts survive the reset.
- Ship a frontend dist rebuilt from this release's source.

---

## 0.5.4 - 2026-06-20 (maintenance fixes folded into 0.6.0)

Maintenance fixes that shipped as part of the 0.6.0 release rather than as a
standalone 0.5.4 tag.

---

## 0.5.3 - 2026-06-08 (RC-5.3 — Correctness, Audit Integrity, and Release Gating)

A correctness and hardening release on top of the RC-5.2 composer train:
operator-set sampling, a release pipeline in which images cannot publish ahead
of their required checks, the orchestrator decomposition and a broad body of
audit-integrity, trust-tier and output-contract fixes. No schema migrations
are introduced. The advisor is now mandatory, so a composer session can no
longer run un-reviewed. The Docker base moves from `python:3.12-slim` to
`python:3.13-slim`.

---

## 0.5.2 - 2026-05-19 (RC-5.2 — Guided Composer, Durable Progress, and Recovery UX)

The large Web Composer release train: the guided-mode wizard, composer
progress persistence, manifest-keyed redaction, interpretation review and
frontend recovery UX.

- The session database requires recreation (stop the service, archive the old
  `sessions.db`, restart), and the session DB and Landscape audit DB are reset
  together on schema cutover.
- `chromadb`, `html2text` and `beautifulsoup4` are mandatory dependencies; the
  `web` and `rag` extras were retired.

---

## [0.5.1] - 2026-05-11 (RC-5.1 — Composer Correctness, Validator Hardening, and Audit-Integrity Coverage)

A correctness and assurance follow-up to RC-5: Web Composer authoring-loop and
validation hardening, the `identity_node_advisory` validator, and `data_dir`
resolved to an absolute path at validation time.

## [0.5.0] (RC-5 — Web UX Composer + Systematic Hardening)

The web application platform for chat-first pipeline composition: three-provider
authentication, session management with versioning, blob storage, secret
management, background pipeline execution with WebSocket progress and a React
frontend. Also the sink failsink pattern and the pipeline composer MCP server.

## [0.4.1] (RC-4.1 — RAG Ingestion Pipeline)

RAG ingestion: ChromaSink for vector store population, pipeline `depends_on`
for run sequencing, commencement gates and readiness contracts on retrieval
providers.

## [0.4.0] (RC-4.0 — Plugins, Contracts, and Correctness)

Dataverse and RAG retrieval plugins, output schema contract enforcement and
the audit provenance boundary. Field normalization became mandatory (the
`normalize_fields` toggle was removed from `CSVSource`, `AzureBlobSource` and
`DataverseSource`), and ChaosLLM, ChaosWeb and ChaosEngine moved to the
external `errorworks` package.

## [0.3.4] (RC-3.4 — Systematic Hardening)

A hardening sprint with no new features: audit integrity, deep immutability,
construction-time validation and exception hygiene.

## [0.3.3] (RC-3.3 — Architectural Remediation)

A remediation sprint driven by full architecture analysis: audit integrity
hardening, layer enforcement, LLM plugin consolidation and the
orchestrator/processor decomposition.

## [0.3.0] - 2026-02-22 (RC-3.2)

Schema contracts, declarative DAG wiring, `PipelineRow` and strict typing at
audit boundaries. The gate plugin subsystem was removed (routing is
config-driven only) and all Alembic migrations were deleted.

## [0.1.0] - 2026-02-02 (RC-2)

Initial release candidate. Core SDA pipeline engine with audit trail,
plugin system, and CLI.

## Historical Changelogs

The root changelog is the visible release-history document. Earlier RC-1 and
RC-2 fragment files were removed during the repository cleanout because their
useful history is represented here and in git history.

<!-- Comparison links — tags created at release time -->
[0.5.1]: https://github.com/dta-au/elspeth/compare/v0.5.0-rc5.0...v0.5.1-rc5.1
[0.5.0]: https://github.com/dta-au/elspeth/compare/v0.4.1-rc4.1...v0.5.0-rc5.0
[0.4.1]: https://github.com/dta-au/elspeth/compare/v0.4.0-rc4.0...v0.4.1-rc4.1
[0.4.0]: https://github.com/dta-au/elspeth/compare/v0.3.4-rc3.4...v0.4.0-rc4.0
[0.3.4]: https://github.com/dta-au/elspeth/compare/v0.3.3-rc3.3...v0.3.4-rc3.4
[0.3.3]: https://github.com/dta-au/elspeth/compare/v0.3.0-rc3.2...v0.3.3-rc3.3
[0.3.0]: https://github.com/dta-au/elspeth/compare/v0.1.0-phase1...v0.3.0-rc3.2
[0.1.0]: https://github.com/dta-au/elspeth/releases/tag/v0.1.0-phase1
