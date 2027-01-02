# Changelog

All notable changes to ELSPETH are documented here. Each entry
keeps what the release was and what an upgrader needs (upgrade actions,
breaking changes, schema-epoch cutovers, required or renamed settings and
removed features).
The full history is in the repository's releases and commit history.
The entries for 0.8.18 to 0.8.21 were shortened later; their
[full text](https://github.com/dta-au/elspeth/blob/63313d3fba8efde5822aa58a0db9c63dad6533d4/CHANGELOG.md)
stays in the commit history.

---

## 0.8.23 (unreleased)

### Upgrade notes

1. Remove any paging cookie, and any starting page other than 1, from the
   FetchXML of Dataverse sources. ELSPETH does the paging.
2. Before anything runs, ELSPETH checks each local file that an output will
   append to, also when no row reaches that output. Repair a refused file or
   choose another output. The check reads the whole file: up to about
   20 seconds for 100 MB, depending on its cells and on whether rows could
   bring new columns. A file that a dependency replaces is left out.
3. A collector whose plugin returns no rows without declaring it now fails that
   group. If the plugin passes its input through, the run ends, as at an
   aggregation. A plugin that filters rows declares
   `passes_through_input` and `can_drop_rows`; a plugin that summarises returns
   an error when it has nothing to give out.
4. Bedrock Prompt Shield, Content Safety and the two Textract steps each
   default to 200 requests a minute. Each part of a text, document, status
   poll, further page and repeat by the AWS library counts as one. At that
   steady rate, allow about 5 hours 20 minutes for 64,000 checks through one
   step. If your quota allows it, raise each rate separately; this example
   doubles two of them. The other services are called
   `aws_textract_inline_analysis` and `aws_textract_document_analysis`. In the
   Web, the operator sets the same rates under `execution_rate_limit`.
   Pipeline authors cannot change them.

   ```yaml
   rate_limit:
     services:
       aws_bedrock_prompt_shield: {requests_per_minute: 400}
       aws_bedrock_content_safety: {requests_per_minute: 400}
   ```
5. New audit and session databases can be read and changed only by the
   account that runs ELSPETH. To give another account access, change the mode
   of the database file, with its -wal and -shm files. An output database
   keeps the mode that it has when you provision it.
6. Failed rows over the row limit of `batch_duplicate_annotator`, `batch_rank`,
   `batch_outlier_annotator`, `batch_paired_preference` and
   `batch_drift_compare` are recorded with the reason `too_many_rows`. Filters
   that look for `validation_failed` need the new word.
7. Provision the target table and the effect ledger of every database output
   before a live run, even if no row reaches it. A missing table stops the
   pipeline before it processes a row.
8. Web pipelines where the operator requires a prompt shield or a content
   safety check: a check inside a branch no longer goes with a join or a
   collector that can give out a row without that branch (`first`,
   `best_effort`, a quorum of some branches). Put the check before the split,
   or use `require_all`. A check that reads only model answers made in the same
   branch may stay there.
9. In the same Web pipelines, a model step whose later question reads an
   earlier answer is refused. Make two model steps and put the check between
   them. A run of a pipeline refused under 8 or 9 cannot be resumed unchanged.
10. Provision a new Sessions database for the Web (epoch 90). An earlier one is
    refused, and there is no migration. Save your pipelines and uploaded files
    outside the application first. Renew the audit database and the payload
    directory with it, see 18.
11. Rename every output and every connection between steps that is called
    `discard`. The name is refused now; as a destination it always drops the
    row. Branches of a fork, a coalesce or a row union may keep it.
12. More faults are found before a run starts, so a pipeline that started
    before can be refused now: an error output that requires a column its rows
    don't have, or is `fixed` and its rows carry a column it doesn't list; a
    text column where a step needs a number; a wrong type in an optional field
    that every row carries; and an expression that reads a column no row can
    have. The message names the step and the column.
13. Rows or documents that Composer saves from your message now ask for approval
    once, including when you import YAML. With auto-save on, the first pipeline
    built from pasted text now waits until you accept it.
14. Declared columns such as `_id` or `_2024` now keep their type. A value of
    the wrong type follows the source's `on_validation_failure`, and an
    optional one that is missing arrives as null, which can change the output
    and the row's hash.
15. If an error in ELSPETH itself stops a run while it hands over a source
    row, the run can't be resumed, also with `snapshot_for_resume: true`.
    Start it again. A run whose input was not read to its end is never
    recorded as completed.
16. A Web run that an update overtook before it began is stored as `cancelled`
    with `settlement: not_started` and the cancellation source `operator`. A
    program that reads runs through the API must know these two values.
17. A Web container that is stopped in the normal way now ends with exit code
    143 (ended by the stop signal) instead of 0. Change any monitoring that
    expects 0. In a container, a second stop signal now ends a pipeline run at
    once with 143, as it does outside one. If your platform sets its own
    entrypoint, switch on its init process, for example `initProcessEnabled`
    on ECS.
18. The Landscape database now uses epoch 61 and ELSPETH refuses earlier
    databases without changing them. Provision a new one and an empty payload
    directory.
    Use `source_read_ordinal` to identify the reading that produced a row
    and `source_error_ordinal` to order validation errors within a source.
    Use `attempt_index` to order attempts within each output effect, even
    in a filtered export.
    Audit exports use format `audit-export-v5`. The portable records file is
    `audit_records.v5.jsonl`. If your settings name
    `landscape.export.serialization_version`, set it to `audit-export-v5`
    or remove the setting to use the default. Before you upgrade, finish
    pending exports and verify archived bundles with the earlier version.
19. Remove `persistence_path` from `ELSPETH_WEB__EXECUTION_RATE_LIMIT` before
    starting Web, even if limiting is disabled. CLI file sharing stays available.
20. Until now each Web run had its own allowance of calls. Now all Web runs on
    all servers share one allowance for each service, 200 calls a minute unless
    you set another number. If you run several pipelines at once, each gets
    less than before. Compare the number with what your provider allows, and
    raise `requests_per_minute` for that service in
    `ELSPETH_WEB__EXECUTION_RATE_LIMIT` where needed. All model gateways count
    as the one service `gateway`, and all Azure OpenAI endpoints as
    `azure_openai`. With SQLite, Web grants at most 1,500 calls a minute in all.

### Fixed

- Stopping a command line run while it waits for permission during startup or input marks it as interrupted.
- **A Web run that waits says why.** When a run can't go on at the moment, its
  page and the run list say so: storage is unavailable, a key it needs is
  missing, or it waits. If a run can't continue at all, the page says that you
  can cancel it and start again. The same reason appears when such a run keeps
  you from starting another.
- **A run that an update overtook says "Not started".** If ELSPETH is updated
  before a requested Web run begins, the page says that nothing was processed
  and that you can start it again. Before, the run looked as if you had
  cancelled it.
- With several servers, a run that one of them set aside after an uncertain
  write is no longer cancelled by another.
- The container image starts ELSPETH under `tini`, a small init process that
  passes signals on and cleans up ended child processes. The AWS package
  switches on the platform's own init process for the Web container.
- **A failed source row and its unfinished input are recorded together.** If an
  error in ELSPETH itself stops a run while it hands over a source row, the
  audit record says that the input was interrupted. Before, it could say that
  the input had been read to its end.
- **Text you were still writing comes back after an expired sign-in.** In the
  same tab, for up to 30 minutes, and only for the same person: a message, a
  prompt file, pasted YAML, an answer on a card, an edited earlier message, the
  instructions for connecting a file. Signing out removes it. Nothing is sent by itself.
- A line break at the end of a setting is refused where only the whole value
  counts: Dataverse domains, and index, field, model, deployment and analyzer
  names, media types and page ranges of the Azure steps. In a Dataverse lookup
  such a value fails its row. In YAML, a text block written with `|` ends with
  a line break; write these values on one line.
- **Replay gives back each accepted row as it was read.** Its fields keep their
  order and its numbers their form: `1.0` stays `1.0`. Before, such a number came
  back as `1`, and the replay could stop. A source column named `_repr` no longer
  stops it either.
- A source column whose name starts with an underscore, or with a digit such as
  `2024`, can be declared with a type under `fixed` and `flexible`. In 0.8.22
  such a source rejected every row or dropped the type.
- A source column named `keys` no longer ends the run at its first row. In
  0.8.22, rename it in the source: `field_mapping: {keys: key_list}`.
- When the AWS library repeats a request to Bedrock Guardrails or Textract by
  itself, the repeat waits for the rate limit too, and the audit record of the
  call says how many attempts were sent.
- If a service repeats the exact key that was sent (16 bytes or more), ELSPETH
  replaces it before it records the answer. All other text stays as it is.
- During ordinary Composer planning, editing and the staged-review reply, if a
  model's answer holds a secret key, ELSPETH discards it and asks once more. An
  advisor checkpoint treats that answer as unusable within its existing two
  attempts; an advisor hint returns no guidance.
- **An empty field no longer costs the row at a safety check.** An empty text,
  a missing value (null), a number or a true/false value in a checked field is
  recorded as "nothing to check", with the field's name. Text inside a named
  list or object is checked too; an unreadable part fails the row. A field that
  the row doesn't have still fails it.
- **A join can't give out a row that a required check refused in one branch.**
  In the Web such a pipeline is refused, and the message says what to change.
- **Where the operator requires a check, a model's answer is checked before the
  next question uses it.** Put the two questions into two model steps.
- `blob_fetch` rejects a partial file (HTTP 206) and reports the status on that row.
- Azure AI, Bedrock Guardrails, Textract, `web_scrape` (including POST) and `blob_fetch` retry HTTP 429 even with an unreadable body or an unknown error name.
- A batch step that gets more rows than it can take says so; before, its rows
  were reported as invalid. `elspeth validate` and the Composer tell the limit
  before the run when no count limits the batch size.
- Composer asks you to check the files it saves for each source together,
  including when you import YAML. It shows how many rows or lines each file
  contains, or says if it cannot count them. Your uploads need no file review.
  Prompt cards also show line counts so you can check the saved instructions.
- The Composer no longer takes a column or field for a secret because of its name.
- Composer model-call progress uses one status line for every request.
- `resume` accepts environment variables and their defaults in the audit database address.
- If a write to a database output fails, the error names the cause without the
  row's values.
- An empty secret in Key Vault stops the command before the run and names the secret.
- **Rows sent to a fallback output keep all their fields.** If a field already
  has the name of one of the three added details, the detail takes the next
  free name. This also holds with `headers: original`, and for rows that are
  refused a second time.
- **A replaced output file keeps its group and access bits.** The new file stays
  private if the owners differ, if an access list is set or if the system
  refuses. New files, numbered files and audit exports are private as before.
- **A CSV output that gains columns keeps the existing text.** Only the new
  headings and empty cells are added. Where an encoding has two spellings for a
  character, the file gets the standard one.
- **A Dataverse query no longer ends early without a word.** The run stops if
  the server promises more records without a link to them.
- **A disk that does not answer is no longer taken for a missing file.** The
  error is reported, and unfinished clean-up is tried again.
- **Collectors check the declared fields of a result before they release it.**
- **Rows and reasons with braces can be approved.** A card for rows the model
  made up, or for one of its decisions, can be approved when its text holds
  braces, as nested JSON does, or a form feed. If an approval is refused, the
  page says why.
- **An approved wording reaches the model as the card shows it.** Wording that
  would change the prompt's own instructions is refused and the card stays
  open. With reviews switched off, such wording gets a card.
- **A closed pipeline proposal says why it was closed** when you accept or
  reject it again.
- **YAML export names the decision that is still open** and where to answer it.
- **Planning goes on when the price of a call is unknown.** The call counts with
  an equal share of the cost limit. A request that reaches the limit says so.
- **An answer that is cut off no longer uses up a repair.** If it happens again
  and again, the senior model is asked.
- **A NUL character in a message or a session title is refused with a sentence**
  that says what to remove.
- **Bedrock Prompt Shield and Content Safety each keep to their configured call rate.**
  A repeat by the AWS library counts too.
- **Downloaded files keep their names.**
- **A proxy's sign-in page is no longer saved as a result** or shown as the
  preview of a file.
- **Every merge records its step.** If the merge record is damaged,
  `explain` reports the error and stops.
- **The approval of a web request covers the whole request.** The card shows the
  address, the method, the body field, the query, the header names and the
  paging. If one of them or a header value changes, ELSPETH asks again.
- **The Composer reads text files in UTF-16 and UTF-32** if they start with an
  encoding mark, and names the encoding. For UTF-7 it says how to save the file.
- **The Composer no longer takes a file's first record for its headings** when
  the source names the columns itself.
- The question about a file's columns reaches you; before, the check for the
  card could refuse the card.
- When you approve a prompt from a file, the card and the answer name the file.
- **After a request that was too large, the message says what was saved** and how
  to go on. It offers the saved version only if there is one.
- **If the database fails while the Composer reads, the edit before it is kept**
  and shown. Before, the turn ended as a plugin crash.
- A run whose source takes the text of an uploaded file can be recorded.
- **An error output is checked against the rows it really gets**: the row that
  entered the step, a refused source row or a refused write. Before, it was
  checked against what the step gives out when it succeeds.
- **A request can use several uploaded files as separate inputs.** Before, only
  the first input could take a file.
- **Two uploads with the same name are told apart.** Each shows its time, and a
  shortened list says how many older files there are.
- **The Composer knows the proposal you haven't accepted yet.** Asked to change
  it, it works on that proposal and no longer writes a new pipeline from memory.
- **An edit that is too long to check is refused before it is saved.** Before,
  every later message in the session failed. The refusal names the length and
  the limit.
- **The history of approvals shows the values you approved**, no longer only the
  model's wording.
- A scraping pipeline that drops the raw page can be imported again. The open
  decision is asked before the first run.
- A model step that reads documents shows its review card with a required
  prompt shield too. A shield reads text fields only.
- After a run or a resume, the CLI names each local output that got no rows and
  still has its earlier file.
- The diagnosis of an output that finished after a lost answer no longer tells
  you to check the target first. It names the finished result.
- **Where you add a file, the page says what happens to it:** the AI assistant may
  read some or all of your files to help you build the pipeline.
- Release leads can compare the published images and the next ones with the
  public advisory database: `python3 scripts/scan_image_advisories.py --help`.

---

## 0.8.22 - 2027-01-02

This release is about editing a pipeline by chat. Refusals name what fits, a
failed turn leaves the pipeline as it was, and long chats keep the user's own
messages for as long as they fit. Upgrading needs new databases and an empty
payload directory.

The last published version was 0.8.19. Also read the upgrade notes of
[0.8.20](#0820---2026-12-01) and [0.8.21](#0821---2026-12-28) for settings,
pipelines and clients. Where they differ, this entry applies. You set up new
stores only once, for this release.

### Upgrade notes

**Before you stop the old version**

1. Finish or abandon open runs and export what you need. Runs cannot be
   continued across the upgrade.
2. Save pipeline definitions and uploaded files outside the application.
   Keep the old installation with its databases and payload directory for
   reading old records.

**New stores**

3. Provision a new Landscape database (epoch 59), an empty payload directory
   and, for the Web, a new Sessions database (epoch 89). Earlier stores are
   refused, and there is no migration.
4. Recreate the sessions you need, attach the files and answer the reviews
   again. Record new reference runs for replay and verification.
5. Docker Compose keeps the CLI's `/app/data` in the volume
   `elspeth_cli_data`. Add it to your backups. Deploy the application and its
   Web client together.

**Settings**

6. The default service rate is 200 requests per minute, up from 60. To keep
   60, set `rate_limit: {default_requests_per_minute: 60}` in CLI settings and
   `ELSPETH_WEB__EXECUTION_RATE_LIMIT='{"default_requests_per_minute":60}'` on
   the Web server. Rates set for a single service still win.
7. Give model, Azure Blob and Key Vault endpoints with their final address.
   Redirects are not followed.
8. Set `ELSPETH_FINGERPRINT_KEY` if a telemetry exporter option holds text
   inside a mapping or a list, such as OTLP `headers`. Ordinary text counts
   too. The run is refused without the key.
9. For model steps, set `max_capacity_retry_seconds` to 3,600 at most and
   `max_tokens` to a positive whole number, at most 131,072 for each query
   through the gateway. Replace `{{interpretation:...}}` in prompts with the
   agreed text.
10. Where a Web deployment requires safety checks, place the prompt shield
    before every model step and the content check after it, and set
    `on_error: discard` on the model step. See
    [Required controls and error routing](docs/reference/configuration.md#required-controls-and-error-routing).

**Pipelines and files**

11. Send rows that a safety check rejects to an output of their own, or
    discard them. An output that also takes accepted rows is refused.
12. With several sources, turn off `snapshot_for_resume` on each of them.
13. In the Web, connect source files through the session's files, not by path.
    Upload the file first if it is not there.
14. With your own CSV `headers`, map every field the output can receive, or use
    `headers: normalized`. Do not rename a field to a name ending in
    `__fallback` or to `__diversion_reason`, `__diverted_from` or
    `__diversion_timestamp`.
15. Start a new file for CSV outputs that append. Lists and objects are
    written as one line of JSON.
16. A CSV output that collects rejected rows can gain columns on the right.
    For a fixed set of columns, set `mode: fixed` and `fields` under the
    output's `options.schema`, and do not name that output as another output's
    `on_write_failure`.
17. Remove repeated keys from settings, lookup files and JSON input. A
    repeated key stops a whole JSON document. In JSON Lines only that line is
    rejected.
18. Before you import a pipeline in the Web, shorten prompt files to 64 KiB
    and system prompt files to 256 KiB.

**Running and resuming**

19. Start one worker for runs whose result can depend on arrival order:
    aggregations that count rows, collectors, merges that can finish early,
    and groups behind a split, a fork or another group. The same holds for a
    local CSV output fed by a split, a fork or a step after a split, fork or
    group, unless a fixed schema declares all its fields. `elspeth join`
    refuses a second worker.
20. Before you resume, allow for repeated requests. A request whose outcome is
    unknown is sent again, also a `web_scrape` with `method: POST`, which
    0.8.21 refused to resume.
21. If a resume says that a CSV or JSON Lines file ends inside a quoted cell
    or a character, repair the end of that file and resume again.
22. Exit code 4 with `error_type` `SinkEffectUnknownError` means that it is
    not known whether an output was written. Check the listed rows at their
    destination before you resume.
23. `elspeth run` in verify mode also compares the results of each step and
    can exit with code 2 although the final output agrees.

**Scripts and clients**

24. In `elspeth explain --json`, `source_row.payload_available` is `null` if
    the payload was not checked. Add `--settings` to check it.
25. In run diagnostics, read `row_index` together with `source_node_id`.
26. Strict Web clients must accept `declared_order` on states, `is_unfinished`
    on versions, `omitted_ids` on reviews and `model_wait` in the run stream.
    A start refused with `execution_not_ready` has `error_type` and `detail`
    inside the response's `detail`.
27. If you read the audit database directly, expect calls with the status
    `sent` that have no result yet, and several rows for one secret in
    `secret_resolutions`. Name columns when you read `token_work_items`.

### What is new

- **Composer edits.** A successful edit lists what it changed, settings
  dropped by a replacement included. Long lists end with the number of
  further changes. A refusal changes nothing and says what would be accepted.
- **Composer reviews.** Approval of rows the assistant wrote applies to exactly
  those rows and is checked when a run starts; the known limits name one
  exception. Open decisions stay visible, and automatic decisions are told
  apart from answers. Read the lookup tables in your pipeline before a run,
  also those the assistant wrote.
- **Long texts and chats.** Azure and Bedrock checks read long text in
  overlapping parts and stop the whole row if one part is rejected. New
  prompts typed into a model step are limited to 100 words and 1,000
  characters; use a file for longer ones.
- **Runs.** The run page says when a model step waits and why, and until when
  if a time is set. Resume says which queries it repeats and which rows need
  checking at their destination. An HTTP 429 from a model service is tried again
  up to the step's time limit, whatever its text or error code says. A model
  answer that reports an error beside its text is not used. In a model step, an
  answer that ends for an unknown reason fails its row, not the run.
- **Records.** Web runs record every lookup of a declared secret.
  Explanations name the source and the row's position in it.

### Known limits

- Start a new file for an output that collects rejected rows. If an existing
  CSV file has a damaged line (an extra cell, or a byte outside the file's
  encoding), the run can stop after rows have been written, and it cannot be
  resumed to the end.
- Use `headers: normalized` on a CSV output that collects rejected rows if its
  input can hold rows that were rejected before. With `headers: original` the
  headings can collide, and the run stops.
- In the Web, a new pipeline can be built with one uploaded file at a time.
  Asking for two at once ends with an error and no draft, and trying again
  does not help. Ask for the pipeline with the first file, then ask to add
  the next one. Before you run it, check that every file is listed as a
  source.
- In the Web, Composer takes a column whose name ends in `_key`, `_token`,
  `_secret`, `_password` or `_credential` for a credential. The file can be
  uploaded and connected, but Composer refuses to inspect it. A request or a
  YAML import fails when a step option uses that name as a key, for example
  in `truncate`. Rename the column before you upload the file, for example
  from `customer_key` to `customer_id`.
- In the Web, type the options of a source directly. An option that takes its
  text from a file can fail in validation or when the run starts. The data
  file of a source is not affected.
- In the Web, a card for data that Composer made up, or for one of its
  decisions, cannot be approved if its text contains two curly braces in a
  row, as compact nested JSON does. The approval ends with a server error. For
  data, ask for the rows as a new file without nesting. For a decision, ask
  Composer to write the step again with a reason that has no braces.
- In the Web, after you approve data that Composer made up, a later change to
  how the source reads the file, for example skipped lines, does not ask for
  approval again. Check the source settings before you run.
- When a run is replayed, a number such as `1.0` in a column that the source
  schema does not declare comes back as `1`. If that changes an output, replay
  stops with exit code 4. Declare the column as `float`.
- The release image carries eight High or Critical advisories in Debian 13
  packages (libxml2 and glibc) for which Debian 13 has no fixed version yet.
  ELSPETH does not use the affected parts. `.trivyignore.yaml` lists each
  one with the reason, and the exceptions expire on 28 February 2027. If you
  build your own image, take the fixed packages when Debian releases them.
- Promises that this release does not meet yet are marked
  "Not yet met in 0.8.22" where they stand in the documents.

---

## 0.8.21 - 2026-12-28

Upgrading from 0.8.20 requires new databases and a new payload directory.
Every routing gate needs an error route. Runs report when a source stopped
short, even if it discards invalid rows. Web servers can continue
interrupted runs.
Review [payload storage and capacity](docs/runbooks/database-maintenance.md#payload-retention) before upgrading.

### Upgrade notes

Work through these sections in order.

#### Before stopping 0.8.20

If coming from 0.8.19 or earlier, follow the intervening upgrade notes first,
without their steps for opening existing stores.
Stop schedules and drain Web runs. With the original release and settings,
preview any interrupted work.

- For a run use
  `elspeth resume <run_id> --settings settings.yaml --format json`. Add
  `--execute` only if `can_resume` is true.
- For a pending export use
  `elspeth export-resume <run_id> --settings settings.yaml --format json`.
  Add `--execute` only if `eligible` is true, and confirm that
  `export_status` is `completed`.

Leave unfinished work in the old store, and check for writes already made
before starting a replacement run. Finish any replay or verification you need.
Finish open Composer drafts, reviews and validation errors, then export the
YAML and keep the input, prompt and lookup files it needs.

Stop all clients. Keep a consistent backup of the old databases, payloads,
change journals and Web data with the application that wrote them; it stays
the reader for old conversations, runs and export bundles. Share links and
library entries do not carry over. There is no automatic migration.
Do not restamp a store or open the new stores with an earlier release.

#### Earlier 0.8.21 builds

Finish pending imports and other work with the build that started them.
Before stopping Web, export readable drafts that pass export checks.
Rebuild library entries whose options took text from an uploaded file: have a
curator other than the publisher recall each one, put the text into the
pipeline and publish again. Remove `elspeth --managed purge` and
`elspeth --managed reconcile-payloads` from scheduled jobs; both exit 2.

Stop all clients and keep the old installation with its databases and files.
Replace Landscape epochs 52–56, the payload folder and Sessions epochs
80–85 together, including an earlier epoch-85 Sessions store. Use a fresh
activation record for a new managed deployment. If the new build refuses a
current Landscape store solely for missing additive indexes, back it up, apply
the statements it prints and reopen it.
When [rebuilding work on the new installation](#web-and-composer), import
the YAML in a new session, recreate proposals and answer any reopened
review cards.

#### Installation

Install 0.8.21 in a fresh Python 3.14 environment with your plugin extras:
`postgres` for PostgreSQL, `security` for SQLCipher, `webui` for Web, `mcp` and
`webui` for Composer MCP. Use the same release and plugins for leaders,
`elspeth join` followers and Web workers. Web workers also need the same
installed packages and versions, Python build, machine type and C library. Read
saved Composer MCP sessions and evaluations with their original release.

#### Databases and storage

From 0.8.20 replace **Sessions epoch 79 with 85** and **Landscape epoch 51 with
57**. 0.8.21 refuses every run database that an earlier release or build wrote.
Choose empty stores and a separate empty or absent payload directory for each
Landscape database: set `landscape.url` and `payload_store.base_path` for the
CLI, and `ELSPETH_WEB__DATA_DIR` for Web, and check any
`ELSPETH_WEB__PAYLOAD_STORE_PATH` override. **For managed SQLite leave the
paths unused**, including the `-wal`, `-shm` and `-journal` files. Even an
empty database file prevents enrolment.

- **SQLite.** Use plain paths without query options or symlink targets for
  writable unencrypted stores. Writes use full synchronous commits and are
  slower.
- **SQLCipher.** Set `landscape.backend` to `sqlcipher` and export the
  passphrase in the variable named by `landscape.encryption_key_env` (default
  `ELSPETH_AUDIT_KEY`). Web uses `ELSPETH_WEB__LANDSCAPE_PASSPHRASE`.
- **PostgreSQL.** Set `landscape.backend` to `postgresql` and connect to the
  primary, with `fsync` and `full_page_writes` on and `synchronous_commit` at
  `on`, `local`, `remote_write` or `remote_apply`. On Aurora connect to the
  writer; only `synchronous_commit=on` is needed. After failover check recent
  commits before resuming work. Update monitoring filters: `application_name`
  becomes `elspeth:<run id>:<process>`.
- **URLs.** Use `sqlite`, `sqlite+pysqlite`, `postgresql`,
  `postgresql+psycopg2` or `postgresql+psycopg`. Web database outputs require
  PostgreSQL. Percent-encode delimiters in usernames and passwords. A SQLite
  output that needs URI options uses a `file:` URI with `uri=true`.
- **External PostgreSQL for Web.** Set
  `ELSPETH_WEB__DEPLOYMENT_STATE_MODE=external-postgresql`, distinct targets in
  `ELSPETH_WEB__SESSION_DB_URL` and `ELSPETH_WEB__LANDSCAPE_URL`, and
  `ELSPETH_WEB__DATA_DIR` and `ELSPETH_WEB__PAYLOAD_STORE_PATH` explicitly. On
  Azure Container Apps include `sslmode=verify-full` and `sslrootcert`
  (`system` or an absolute path) once each in both URLs, and remove `dsn`,
  `conninfo` and `requiressl`. Omit `gssencmode` or set it to `disable`.
- **Change journal.** It is off by default; set `landscape.dump_to_jsonl` to
  `true` to keep one. PostgreSQL also needs `landscape.dump_to_jsonl_path`.
  Keep [journals with their backups](docs/runbooks/backup-and-recovery.md#cli-change-journal-backup-and-restore).

#### Settings and launch

- Use UTF-8 YAML. Move values from `<name>.local.yaml` files, Dynaconf hooks,
  includes and `DYNACONF_*` variables into the settings file or `ELSPETH_*`
  overrides, and replace markers that refer to Dynaconf's own settings.
- Put `.env` in the working directory or name it with `--env-file`. Export
  variables for MCP and Web servers started directly. LiteLLM defaults to
  production mode; export `LITELLM_MODE=DEV` if you need it.
- Remove every `ELSPETH_ACTIVATION_*` variable from ordinary CLI environments.
  Even one requires managed launch.
- Remove duplicate YAML keys, and source, queue and output names that differ
  only in case. Keep one environment variable per setting.
- Remove `${NAME}` placeholders from inline `lookup` data on `llm` components
  and from `field_mapping` on `dataverse` outputs.
- Remove trailing line breaks from component names, route labels and
  destinations. The top-level file counts towards the limit of three files in
  a `depends_on` chain.

#### Pipeline validation

**Add `on_error` to every entry in `gates`**, including Web imports.
Leave `commencement_gates` unchanged. Use a named sink to keep the
original row, `discard` for no output, or the eligible closer of the
enclosing region inside a branch. An expression error, null result or
unknown route affects that row.

- An expression may grow by 4,194,304 characters or items in total, and
  integer products stay within 4,300 digits. A refusal takes the error route.
- Check `guaranteed_fields` and required fields. A `text` or `blob_rows`
  source that cannot produce them fails validation. A missing guarantee
  follows `on_validation_failure`, a missing field promised by a step
  `on_error`.
- Keep one result per enclosing member for a collector nested in another scope
  or on a branch ending at a coalesce or row union.
- Use separate output paths and a separate audit export path. For numbered
  files use `mode: write` with `collision_policy: auto_increment`; to collect
  rows in one file use `mode: append` with
  `collision_policy: append_or_create` and one format for all writers.
- CSV allows 1,000,000 decoded characters per field and 10,000,000 per record.
  S3 uses `max_record_chars`.
- Web uploads need CSV headers that remain distinct after normalisation. File
  names over 200 UTF-8 bytes are shortened. For headerless data set `columns`.
- Use valid UTF-8 text in decoded fields and column names. With `hz`,
  `iso2022_*` or `utf-7`, an undecodable record can end the read.
- The CLI has no file staging command. For HTTP input use `blob_fetch`. For
  your own files make a [preparation run](examples/prepare_payloads.py) after
  [validation and any enrolment](#payload-retention-and-restore). A step
  reading an invalid or unregistered reference gets a row error that stays
  with the row across resume; correct it and start a new run.

#### Services and retries

- Replace sample connection values. Validation rejects marked examples with
  `unfilled_placeholder_option`.
- Startup rejects `composer_model` and `composer_advisor_model` values whose
  provider LiteLLM resolves differently. Prefix a custom OpenAI-compatible
  model with `openai/`. Use nonblank endpoint keys and printable ASCII header
  values. For OTLP remove `-bin` and duplicate names.
- Unset `AZURE_OPENAI_AD_TOKEN` when an Azure model has an explicit key, and a
  nonempty `AWS_BEARER_TOKEN_BEDROCK` when Bedrock has an explicit AWS key pair.
- Set `ELSPETH_FINGERPRINT_KEY` before running with credentials in URLs: fixed
  ones, row values, document URLs and redirects. Without it such rows fail. In
  `web_scrape` a function key or `jwt` belongs in the fixed `url`. Keep the key
  and credentials until the run finishes.
- Use `{secret_ref: NAME}` for authorised Web credential options, and check
  each `secret_wiring_allowlist` path. Remove rules for options written to
  output.
- For each `azure_blob` rule with `option_key` `sas_token` or `client_secret`,
  add `origin`, for example `https://name.blob.core.windows.net`. Without it
  the Web server does not start. For managed identity add a rule for each
  storage account address and component type, with
  `option_key: use_managed_identity` and `origin` and without `secret`.
  Leave `origin` out of all other rules, `connection_string` included.
- Copy the current address of a Power Automate flow that uses managed identity
  or a service principal if its host is under `logic.azure.com`. Update
  `trigger_url`, `allowed_origin` and `power_automate_allowed_origins`.
- Set rate limits under `rate_limit.services.<service>` or in
  `ELSPETH_WEB__EXECUTION_RATE_LIMIT`. A service without
  `requests_per_minute` inherits `default_requests_per_minute` (default 60).
  Waiting has no time limit unless you set `default_limiter_wait_seconds` or a
  service's `limiter_wait_seconds`. A transform then sends
  `limiter_wait_exceeded` to `on_error`; sources and preflight fail the run.
- Budget for extra model calls. `retry.max_attempts` includes the first
  attempt and defaults to three. The `llm` source and invalid structured
  answers are now retried. Capacity retries come on top, and Composer can make
  two further calls after a malformed reply.
- `fields: all` on `keyword_filter`, `azure_content_safety` and
  `azure_prompt_shield` includes text and keys inside objects and lists. On
  the Azure plugins a text over 10,000 characters fails the row.
- On the Web keep the `web_scrape` body limits at or below 10,485,760 bytes.
  Recheck selectors, pagination and Markdown output: the HTML parser is lxml
  and markdownify replaces html2text. Encode spaces in addresses as `%20`.

#### Extensions and audit readers

Rebuild custom plugins against the [current interfaces](#plugin-and-audit-contracts).
Update audit consumers for export v4 and source snapshot v3. Remove
`landscape.export.serialization_version` or set it to `audit-export-v4`.
Handle `missing` instead of `purged` when a referenced file is absent.
Reproducibility grades are `full_reproducible` and `replay_reproducible`;
`attributable_only` is gone. Read `sink_effects.role` in place of
`sink_effect_streams.role`. For Composer MCP use a new `--scratch-dir` and
check [Composer integrations](#composer-integrations).

#### Replay and verification

Capture again in the new store and keep its stored payloads. For a capture,
replay or verification:

- put `payload_store`, `run_mode`, `landscape.url`, concurrency and plugin
  settings in YAML and remove their environment overrides
- set `pool_size: 1` on each multi-query LLM step or its profile, unless it
  uses `query_input_mode: ordered`
- use supported built-in plugins without Key Vault
- set `telemetry.enabled` and `landscape.export.enabled` to `false`
- leave out `depends_on`, `collection_probes`, `commencement_gates` and LLM
  tracing

To replay or verify, set `replay_from` to the run ID of a capture that ended
`completed`, `completed_with_failures` or `empty`, `run_mode` to `replay` or
`verify` and `concurrency.max_workers: 1`. Keep all
other settings the same. Do not join or resume such a run.

#### Payload retention and restore

**0.8.21 never removes a file from the payload directory.** Plan disk space for
it and do not delete files by hand. Remove `payload_store.retention_days`,
`payload_store_retention_days` and `ELSPETH_WEB__PAYLOAD_STORE_RETENTION_DAYS`;
even the old default is refused. Disable cleanup jobs: `elspeth purge` exits 2.
Remove `PurgeManager`, `update_grade_after_purge` and payload deletion calls
from scripts. On shared storage set `payload_store.shared: true`.

Check each pipeline with `elspeth validate --settings settings.yaml`.

**For managed deployments, enrol before first use.** Existing stores cannot be
adopted. Follow the [Web systemd procedure](deploy/linux-systemd/README.md) or
[CLI enrolment](docs/runbooks/database-maintenance.md#enroll-before-first-use).
Validate before you set the activation variables, because `--managed` excludes
`validate`. Run the enrolment once and continue only if it exits 0. Otherwise
keep the installation offline for inspection and do not repeat it. Managed
pipeline commands need `--settings`, and no managed command takes `--env-file`.

Back up databases and payloads together and restore them from the same backup,
following the
[enrolled SQLite restore procedure](docs/runbooks/backup-and-recovery.md#restore-an-enrolled-sqlite-deployment).
Never re-enrol restored stores. Keep an enrolled PostgreSQL deployment offline
if it needs restore.

#### Web and Composer

For external PostgreSQL run `elspeth doctor deployment --init-schema` against
the fresh targets, then `elspeth doctor deployment`. Require exit 0 and
`OK landscape_commit_route`.

New stores hold no people or roles. Create and appoint the administrator once.
On managed installations use the
[service account commands](deploy/linux-systemd/README.md#first-administrator-with-closed-local-registration)
before starting Web. Otherwise use the commands below. For another sign-in
provider run only the second one, with the provider's name and the person's
provider subject.

```sh
elspeth composer users add "$username" --data-dir "$ELSPETH_WEB__DATA_DIR"
elspeth composer users bootstrap-admin local "$username" \
  --note 'Initial installation' --data-dir "$ELSPETH_WEB__DATA_DIR"
```

Start Web and require HTTP 200 and `ready: true` from `GET /api/ready`. Update
clients from `/openapi.json` and the [Web API changes](#web-api-changes). Give
people who build or run pipelines the role `user`; an administrator needs a
second account for that.

- Import an edited copy of the YAML in a new session. Omit `checkpoint`,
  `collection_probes`, `commencement_gates`, `concurrency`, `depends_on`,
  `max_bound_region_depth`, `max_expand_group_width`, `rate_limit`, `retry`,
  `run_mode`, `replay_from`, `telemetry`, `metadata`, `llm_profiles` and
  `default_llm_profile`. Use named `sources` and lower case names, and quote
  IDs outside ±9,007,199,254,740,991.
- **Import YAML** lists missing inputs, prompts and output paths. Re-enter
  options marked `Not exported`.
- Check the order of sources, branches and routes. Runs, shares and files now
  keep declaration order, which decides `merge: union` for both values of
  `union_collision_policy`. Compare old results where the order matters.
- Ask the planner for every required prompt shield and content safety step.
  Cover earlier and joined copies of a model answer by name or with
  `fields: all`.
- Complete open reviews before execution or publication. Changed prompts,
  terms or upstream paths can reopen them. Library entries need file-backed
  content in the pipeline and profile-bound sources.
- Edit structured prompts in `prompt_template_parts`, or send
  `prompt_template` with `prompt_template_parts: null` for plain text.
- Keep messages and edits within **10,000 characters**.

#### Stopping and recovering runs

- Keep `checkpoint.enabled` true, and `snapshot_for_resume: true` if a single
  `csv` or `json` source must supply unread rows (up to 64 MiB).
- CLI resume refuses JSON array, document, S3 and Azure Blob outputs and
  `web_scrape` with `method: POST`. Check what already arrived before you
  start such a run again. Before resuming a `mode: write` output check that
  nothing else has written to the file; the resume can replace it.
- For a Dataverse write marked `UNKNOWN`
  [check the destination](docs/runbooks/sink-effect-recovery.md#finish-the-work-after-unknown)
  before starting a new run.
- Ctrl-C or a termination signal normally pauses CLI work with exit 3. Allow
  about 90 more seconds for the SQLite write lock. Web allows 30 seconds.
- `elspeth join` can report `interrupted` without `worker_id`, and exits 1 with
  `RunTakenOverError` if another worker has taken over the run.

**Web recovery.** The new server cannot continue Web runs accepted before the
upgrade; submit that work again. Web checks eligible runs at startup and every
`orphan_run_check_interval_seconds` (default 300) and stops after 20
leaderships without progress. Keep plugins, profiles, credentials, rate limits
and settings stable. In the server log:

- `run_recovery_deferred`: restore what `cause` and `operator_action` name.
- `run_not_continued_for_its_owner`: check the account and session.
- `run_pipeline_recovery_required`: check external writes and the owner before
  cancelling. The reason is in `runs.recovery_required_reason` in Sessions.
- `run_recovery_continuations_used_up`: check outputs before starting again.
- `run_recovery_record_damaged`: arrange repair; use a new session meanwhile.

**CLI takeover of a Web run.** Stop Web recovery first and use matching
settings and stores, with `--managed` on enrolled installations. Undecided
rows can repeat steps and paid provider calls.

1. If the run is `interrupted` or `failed`, go to step 3. If it is `running`,
   wait for the leader to leave or its lease to expire.
2. Preview `elspeth abandon <run_id> --settings settings.yaml --format json`.
   It can permanently settle outstanding work. Repeat with `--execute` only if
   `admissible` is true, `forecast_abandoned_tokens` is null and
   `resume_reason` names Web ownership as the only obstacle. Confirm that
   `run_status` is `interrupted`.
3. Preview `elspeth resume <run_id> --settings settings.yaml --format json`
   and repeat with `--execute` if `can_resume` is true. For an audit export
   use `export-resume`.

After Ctrl-C during this resume, Web can continue the run when it restarts.
To end it, choose **Cancel** on the run page.

#### First run and reporting

Run a small known-good input with separate test outputs:
`elspeth run --settings settings.yaml --execute --format json`.
Expect exit 0, `completed`, matching `total_rows` and `succeeded`, zero
`discarded_by_source` and `sent_to_fallback` and an empty `sources_cut_short`.
Check [run results](#run-results) before restarting schedules.
`elspeth health --json` reports the database under `checks.database`.

### Web API changes

See also the [desktop API changes](docs/reference/remote-desktop-api/0.8.21.md).

- Complete `POST /api/auth/sso/complete` with the cookies of the browser that
  began sign-in. `POST /api/auth/verify-email` returns
  `{"status":"verified"}`; sign in with the password afterwards. Local sign-in
  failures return 401 `Invalid credentials` for every reason.
- Times in `PATCH /api/composer-preferences` need `Z` or an offset.
- Import: send only `yaml` to
  `POST /api/sessions/{id}/state/yaml/missing-files`, upload the files with
  `POST /api/sessions/{id}/blobs`, then send `yaml` with the bindings to
  `POST /api/sessions/{id}/state/yaml`. An open choice between a missing prompt
  file and a common prompt returns 400 `import_prompt_files_missing`.
- Shares return 422 `shared_pipeline_name_not_text` or
  `shared_pipeline_unreadable` for a bad name or snapshot. Execution returns
  422 `literal_credential_not_durable` or `environment_reference_not_durable`
  for values that need a Web reference.
- To retry `POST /api/sessions/shared/{token}/import`, send a canonical UUID as
  `Idempotency-Key` from the first request on.
- To retry a launch, send `POST /api/sessions/{id}/execute?state_id={state_id}`
  with a UUID as `execution_key` in the body, and reuse both. On 428 show the
  risk to the user and resubmit with `fanout_ack_token` or `secret_ack_token`
  only after approval.
- On 409 `composition_state_unavailable` ask the user to confirm the offered
  version. Then send `POST /api/sessions/{id}/state/revert` with a fresh UUID
  as `operation_id`, `revert_target.state_id` (or `"empty"` if offered) as
  `state_id`, and the unavailable version as `expected_current_state_id`.
- `GET /api/sessions/{id}/state/versions` can return entries with
  `error_type` and no graph.
- `stored_graph_unavailable` and 500 `audit_integrity_error` need repair, not
  a retry.
- Proposals can return 409 `proposal_base_state_changed`, 422
  `proposal_tool_not_eligible` or 422 `proposal_required_controls_changed`
  (read `detail.missing_controls`). Request a new proposal.
- With `include_tool_rows=true` read the `stored_*_hash` fields.
- Handle the WebSocket frame `waiting`, which has only `run_id`, `event_type`
  and `since`.
- `POST /api/runs/{id}/cancel` can return 409 after recording the
  cancellation, which takes effect after repair.
- In discard summaries one step can have several `transform_validation`
  entries, one per `reason`.
- Each Web process allows four run output downloads per user at once. Others
  wait up to 60 seconds, then get 429.

### Plugin and audit contracts

- Scripts that start runs create `stage` with `RunPayloadContext.stage`, store
  each input with `stage.store.store_as`, pass `payload_admission` and
  `payload_policy` to `begin_run` and then call
  `stage.activate(token=leader_token)`.
- [Custom sources](docs/contracts/plugin-protocol.md) that cannot finish record
  the reason with `ctx.record_validation_error` and raise
  `SourceNotReadToEndError` with that `error_id`.
- Outside `BaseTransform` implement `author_promised_output_fields()` and set
  `flush_may_emit_multiple_rows`. Custom `BatchTransformRuntime` classes need
  `longest_call_seconds`, and `batch_wait_timeout` must fit within it.
- Check custom sinks against `SinkProtocol`, including `write_target()`,
  `declared_display_headers()`, `bind_original_header_contract()` and
  `_log_diversions()`. `configure_for_resume()` must not change the write mode
  or collision policy. `SinkCapabilities.default_file_extension` is gone.
- HTTP clients catch `HTTPResponseBodyRefused` and `LimiterWaitExceeded`, pass
  a `response_classifier` to `AuditedHTTPClient` and supply `parse_response`
  for sink effect posts.
- Transform errors are dictionaries with string keys and a recognised
  `reason`. Do not use `repr`, `representation`, `serialization_error` or
  `__non_canonical__` as root keys, or `__evidence_redacted__` at any level;
  they can stop the run. Keep ordinary detail within 1 MiB. Check for
  `__evidence_redacted__`, `serialization_error` and `_omitted` counts before
  reading nested fields.
- CSV audit deliveries use `audit_records.v4.jsonl`, with `rate_limit_policy`,
  `limiter_wait_ms` and `claim_first_attempt`. Record hashes change. Keep v3
  bundles with their original reader.
- Import `RowDataState`, `RowDataResult`, `CallDataState` and `CallDataResult`
  from `elspeth.contracts.row_data`, and `ValidationErrorSchemaMode` from
  `elspeth.contracts.audit`.
- `run_sources.lifecycle_state` has `cut_short` and no longer `loaded`.
- Callers of `can_resume` handle `AuditIntegrityError`. Count
  `StartedWorkHandedBack` as a failed attempt of an undecided row.

### Composer integrations

- Use `ComposerHint` objects for hints. `list_sources` and `list_sinks` omit
  `composer_hints`; use `get_plugin_schema` or `get_plugin_assistance`.
- Pass typed history from `elspeth.contracts.composer_messages` and mark human
  text with `user_authored=True`.
- Read `error_code` and `validation_errors` for argument errors. An explicit
  null description in `set_metadata` is refused.
- Read connection names from `validation.errors[].component`.
- MCP callers check `isError`. `list_sessions` and `delete_session` no longer
  return `state`.
- Planner and tool refusal codes are lower case. `DISCOVERY_ONLY` is gone, and
  an unoffered tool gives `tool_not_offered`.
- Handle `failed` in `ComposerToolStatus`. Tool records use
  `admission_reference`. Read `composer.private-tool-evidence.v2`,
  `tool_proposal_created.v2` and `pipeline_proposal_created.v4` with this
  release.

### Run results

The table gives `execution_result.status` and the CLI exit code.
In `run_completed.status`, `empty` appears as `completed` and
`completed_with_failures` appears as `partial`.

| What happened | Result for an otherwise clean run |
|---|---|
| No rows were taken, including a source discarding all rejected records | `empty`, exit 0 |
| Some rows succeeded and the only other rows went from an output to its fallback | `completed`, exit 0 |
| A step failed or an output discarded a row, and some rows succeeded | `completed_with_failures`, exit 1 |
| A source quarantined rows, even if the output diverted or discarded them | `completed_with_failures`, exit 1 |
| Work was taken but nothing succeeded or counted as quarantined | `failed`, exit 2 |
| A source stopped short and some rows succeeded | `completed_with_failures`, exit 1 |
| A source stopped short and no rows succeeded | `failed`, exit 2 |

An output schema mismatch follows `on_write_failure`. To retain varied rows
use a fallback with `schema: {mode: observed}`. After a short read correct the
input named in `sources_cut_short` and start a new run; earlier rows can
already be in the outputs. If the failure report cannot be read, expect exit 4.
With `--format json` read the result on stdout and logs on stderr.
`run_completed` adds `discarded_by_source`, `sent_to_fallback`,
`rows_split_or_combined` and `sources_cut_short`. Treat null counts as
unavailable.

### Changed and fixed

- Outputs: CSV, JSON, Azure Blob and S3 outputs follow `on_write_failure` for
  undeclared fields. Database outputs insert rows with different sets of
  fields. Dataverse sends only the first valid row for an alternate key in
  each write; later ones take `on_write_failure`, so `discard` loses them.
- Sources: CSV and S3 CSV reject one undecodable record and carry on. Local
  JSON Lines and text sources read pipes and standard input.
- Execution: resume finishes open writes first and restores pending
  rejections, group losses and aggregations. Gates after a coalesce can route
  to another step, and row unions observe their deadline.
- Services: Power Automate flows must return UTF-8 JSON. Azure AI Search
  limits encoded IDs to 256 bytes.
- Composer: a daily token limit counts the usage providers report, so a call
  without usage figures no longer blocks later calls that day. A provider that
  never reports usage is not limited, and open calls can pass the limit. Import
  and **Checks** name the step missing a prompt. The **Files** panel names the
  steps that use a file before you delete it.
- CI: a release pull request runs in full when it is ready for review or
  labelled `ci:run-release`.

### Known limits

- A Web run can show **running** while it waits for a store, credential,
  active account or decision about an external write. Check the
  [recovery log messages](#stopping-and-recovering-runs) before cancelling.
- A provider may charge for calls still open at interruption.
- Parts split from one row can reach the next step in a different order each
  time. Batches closed by `count` or `batch_count` can then group different
  parts, and a `first` join can pick another branch. Let such batches close at
  the end of the source if their groups matter.
- Replay and verification can stop with exit 4 if an interrupted row changed
  route, a response header cannot be reproduced, a shared file was late for
  some rows or evidence for a file reference is missing. Capture a new run.
- A guarded chat can stay blocked while its history includes a message over
  10,000 characters. Start a new chat.
- A CSV upload can fail readiness if the default separator hides required
  columns. Set `delimiter` on the source.
- An outage of a model service can cost rows or end a resume. Send failed rows
  to a named output and resume once the service answers.
- The Web server keeps some memory for each plugin setting that a Composer
  check refuses, until it restarts.

### Publication and acceptance

Automatic image publication from main remains on hold. Tagging and publication
follow required checks and the protected merge. Operator signing, live
provider acceptance and deployment remain separate.

## 0.8.20 - 2026-12-01

The per-row input cost estimate on LLM nodes, added in 0.8.19, is removed. Web
server recovery honours a user's cancel, a stopped resume writes the rows it
had already decided, and a merge fired by a lost branch reaches its sink.

### Upgrade notes

- **No schema epoch change.** The session epoch stays at 79 and the Landscape
  epoch at 51, so 0.8.19 session and Landscape stores open unchanged. This
  authorizes no migration, reset, restamping or downgrade.
- **Upgrading from 0.8.18 or earlier: apply the 0.8.19 and 0.8.18 upgrade
  notes first.**
- **Finish or abandon interrupted runs before upgrading.** Resuming a run
  across a release is not supported.
- **Run `elspeth join` followers on the same release as their leader.** With
  `llm_profiles` in the settings, an earlier follower is refused with
  `join_refused`.
- **Breaking: the `/validate` response no longer carries `known_costs`.**
- The `llm`, `webui` and `all` extras no longer declare `tiktoken`; it stays
  installed through LiteLLM.
- A run fails with `AuditIntegrityError` when the recorded losses of an
  undecided aggregation group contradict the group's record.
- An operator LLM profile can set `pool_size` to bound concurrent calls.
- `rows_coalesced` includes merges fired by a timeout or end of input.

### Publication and acceptance

The 0.8.20 tag and container publication follow successful required checks and
the protected merge.

## 0.8.19 - 2026-11-30

Web server recovery settles stuck runs with a reason, prompt-guard checks carry
the check's prompt in every call, and large numbers in stored canonical JSON
are read exactly.

### Upgrade notes

- **No schema epoch change.** The session epoch stays at 79 and the Landscape
  epoch at 51, so 0.8.18 session and Landscape stores open unchanged. This
  authorizes no migration, reset, restamping or downgrade.
- **Upgrading from 0.8.17 or earlier: apply the 0.8.18 and 0.8.17 upgrade
  notes first.**
- **Finish or abandon interrupted runs before upgrading.** Resuming a run
  across a release is not supported.
- **Runs stopped by the system end `cancelled` with a reason:** cancellation
  source `reconciler`, `settlement: stopped_by_system` and the reason in
  `error`. Anything that reads `cancelled` as a user's decision should check
  `cancellation_source` or `settlement`.
- **Runs already marked as needing recovery stay held** until the user cancels
  them.
- Prompt-guard audit records are version 3. A custom `PromptGuardClient`
  subclass must implement `plan_calls`, `inspect_call` and `request_context`.
- When the summary of a failed run cannot be read, `elspeth run` reports its
  counts as unknown, never as 0. JSON `run_completed` events carry
  `outcome_counts_known`.
- `response_lost` rows can carry `cause` and `refusal_type` in their evidence.
- A database sink write whose result exceeds the evidence bound fails and
  rolls back.
- Diagnostics and MCP show stored numbers of 2**53 or more in float notation,
  and CSV audit-export bundles that hold them now verify.
- `azure_content_understanding` sends rows with `contents: null` or an invalid
  `kind` to `on_error` as `malformed_response`.
- `web_scrape` refuses CSS selectors that cannot match, such as `p::before`.
- `elspeth abandon` refuses a run that failed or completed after its check.
- A collector flush that quarantined some members completes the run with
  failures (exit 1).

### Publication and acceptance

The 0.8.19 tag and container publication follow successful required checks and
the protected merge.

## 0.8.18 - 2026-11-26

Canonical form v2 for new runs, a credential check on prompt files and each
model message, a release image whose web server starts, and the removal of the
Chroma plugins.

### Upgrade notes

- **No schema epoch change.** The session epoch stays at 79 and the Landscape
  epoch at 51, so 0.8.17 session and Landscape stores open unchanged. This
  authorizes no migration, reset, restamping or downgrade.
- **Upgrading from 0.8.16 or earlier: apply the 0.8.17 and 0.8.16 upgrade
  notes first.**
- **Breaking: Chroma support is removed.** Remove `chroma_sink`,
  `rag_retrieval` and `collection_probes` entries before upgrading; pipelines
  that name them are refused. `azure_ai_search` is unaffected. Existing
  collections are not touched.
- **Finish CLI runs before upgrading.** New runs record canonical version
  `sha256-rfc8785-v2`. A run recorded under an earlier version cannot be
  resumed (`canonical_version_changed`), joined, replayed or verified.
  `elspeth explain` and export still read it.
- **Finish interrupted web runs before upgrading.** A web run admitted under
  0.8.17 is refused on resume as `IMPLEMENTATION_CHANGED`.
- **Sessions database: up to 12 connections per application process.** On
  PostgreSQL size `max_connections` for that across all replicas, plus
  Landscape, jobs, probes and operator connections.
- **Web file uploads accept files up to 50 MiB by default**
  (`ELSPETH_WEB__MAX_UPLOAD_BYTES`). A reverse proxy must allow that size too.
- `elspeth join` refuses with `join_not_ready` until the leader has registered
  the graph. It exits 0 when the leader finishes the run, 2 when a running run
  has no live leader and 3 when the follower was evicted. Read `run_status` in
  the `departed` event for the run's outcome.
- `elspeth run`, `resume` and `join` exit 4 when an integrity error coincides
  with a lost lease, membership or leadership.
- The composer's credential check is best effort. It covers each message sent
  to the model and prompt files before they are saved, which can return 422
  `credential_material_rejected`.
- Accepting a proposal with an oversized prompt file returns 413
  `prompt_file_too_large`.
- Audit consumers that count attempted model calls should also read
  `context.refused_call` in fence-refusal events.
- Pipelines the runtime refused at run start now fail Composer validation.
- Without `ELSPETH_WEB__COMPOSER_PLANNER_MAX_REQUEST_BYTES` the byte maximum is
  8 bytes per token of `ELSPETH_WEB__COMPOSER_CONTEXT_MAX_PROMPT_TOKENS`. If a
  proxy in front of the model gateway limits bodies, set it below that limit.
- The Composer retries a provider 429 within the request's deadline, and sends
  a request refused as too large once more with earlier turns left out.
- **Do not enable a composer token quota on this release.** A failed provider
  call's usage is recorded as unknown and refuses the user's later calls.

### Publication and acceptance

The 0.8.18 tag and container publication follow successful required checks and
the protected merge.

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
