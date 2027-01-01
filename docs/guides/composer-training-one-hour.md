# Web Composer in One Hour — Draft Training Plan

**Status:** DRAFT v1 (2026-08-30). Written against branch HEAD `39ce17e2c`.
**Format:** small-group session (4–8 people), one trainer, one hour, hands-on.
**Slides:** [`composer-training-one-hour-slides.html`](composer-training-one-hour-slides.html)
— a self-contained deck, one slide per numbered slide below, with these
speaker notes built in (open in a browser; `N` toggles notes, `P` prints one
slide per page).
**Purpose of this document:** a slide-by-slide, minute-by-minute plan that can
be turned directly into a deck and a spoken presentation. Every slide has
(a) the bullets that go on the slide, (b) speaker notes, and (c) where
applicable a demo script using the exact strings the UI shows.

---

## 0. Audience, outcomes, and pitch

**Audience.** Competent adults who have never used ELSPETH. Assume they know
what a CSV, a URL, a browser tab, and an LLM are. Do **not** assume they know
what a pipeline is, why anyone audits one, or what "validation" buys them.
The first principles taught here are ELSPETH's, not computing's.

**By the end of the hour every participant can:**

1. Explain a pipeline as *Sense → Decide → Act*, with *Audit* recording all three.
2. Build, validate, and run a pipeline in the Composer from a plain-English
   request, and read the graph, spec, and YAML it produced.
3. Distinguish an auto-applied, versioned change from a pending **proposal**
   (Accept / Reject), and act on a **decision the LLM made** (Acknowledge /
   Approve / Change…).
4. Say what the Audit panel's six rows mean and why some **block a run** and
   others are **advisory**.
5. Name the four advanced shapes (fork + coalesce, row union, scope + collector,
   batch aggregation) and know which one a given problem needs.
6. Get work *out*: Export YAML, Import YAML, Share inspect link, revert a version,
   fork a message, and switch the detail level.

**The pitch in one line (use it verbatim on slide 1 and slide 37):**

> "Validation and audit are part of the workflow, not after-the-fact
> diagnostics." — `AGENTS.md`

---

## 1. Trainer pre-flight (do this before the session, not during)

| # | Item | Why |
|---|------|-----|
| 1 | A deployment with a working composer LLM and a required-control implementation (prompt shield + content safety) authorised. | Segment 5's best teaching moment — the planner authors the required controls — only fires if the deployment has them. Check `Checks` shows `Audit ready` on a known-good session. |
| 2 | One trainer account plus one account per participant. Every fresh account starts on the **first-run tutorial**; decide (see §3, Segment 2 variant) whether participants do it as pre-work or skip it. | `App.tsx`: a new account lands on the tutorial, not the composer. |
| 3 | `examples/threshold_gate/input.csv` on the trainer machine and on each participant's machine (8 rows: id, name, amount, category). | The hands-on build in Segment 3. |
| 4 | **Pre-built sessions in the trainer account**, one per advanced shape (Segment 6): fork + coalesce with two LLM reviewers; row-union A/B; scope + collector over exploded pages; batch aggregation. Name them so they sort visibly in `Find a session…`. | Planner turns on advanced shapes take real time. Build once, load live. |
| 5 | One session deliberately left with a **validation error** (e.g. an LLM node whose required field is not produced upstream). | Segment 7 demo of the humanised error. |
| 6 | Trainer account: detail level on **Standard**; `Composer preferences → Reset tutorial` available if you intend to run the tutorial live. | Segment 8 flips the level live; the flip is the demo. |
| 7 | Project the browser at ≥ 960 px width. Below that the two panes collapse to a `Compose` / `Pipeline` switcher and the resize handle disappears. | The whole shell tour assumes the two-pane layout. |
| 8 | Have `?` (keyboard shortcuts) and `Ctrl+K` (command palette) ready as fall-backs when a button is hard to find on a projector. | |

**Timing reality check.** One hour is enough for one live build and one live
advanced load. It is not enough for participants to build an advanced shape
themselves. The plan is: participants build the simple pipeline (Segment 3)
and add an LLM to it (Segment 5); the trainer demonstrates the advanced shapes
(Segment 6) from pre-built sessions.

---

## 2. Minute-by-minute overview

| Min | Seg | Title | Mode | Slides |
|-----|-----|-------|------|--------|
| 0–5 | 1 | Why this exists: a pipeline, and why it must be auditable | Talk | 1–4 |
| 5–11 | 2 | The shell: what is on the screen | Trainer demo | 5–8 |
| 11–24 | 3 | Your first pipeline: threshold gate, from a sentence | **Hands-on** | 9–14 |
| 24–28 | 4 | What just happened: committed changes, validation, the run | Talk over their screens | 15–17 |
| 28–38 | 5 | Adding an LLM: the decisions the LLM made, and the controls the deployment requires | **Hands-on** | 18–22 |
| 38–47 | 6 | Advanced shapes: fork/coalesce, row union, scope/collector, aggregation | Trainer demo (pre-built) | 23–27 |
| 47–53 | 7 | Trust and evidence: readiness rows, failures explained, what the run recorded | Trainer demo | 28–31 |
| 53–58 | 8 | Getting work out: YAML, review links, versions, forks, detail level | Trainer demo + quick try | 32–35 |
| 58–60 | 9 | Recap and where to go next | Talk | 36–37 |

---

## 3. Segments, slide by slide

Slide bullets are what goes on the slide. *Speaker notes* are what you say.
**Demo** blocks use the UI's exact strings in `code`.

---

### Segment 1 — Why this exists (0–5 min, slides 1–4)

**Slide 1 — Title.**
- ELSPETH Web Composer in one hour
- "Build and run auditable data pipelines." (the login-page tagline)

*Notes.* Say the tagline, then the one-line pitch. Tell them the plan: they will
build one pipeline themselves, add an LLM to it, and watch the harder shapes.

**Slide 2 — What a pipeline is.**
- Rows come in. Each row is processed the same way. Rows go out.
- **Sense** — "Read data in — files, APIs, or a sentence you type."
- **Decide** — "LLMs, rules, or gates rate, classify, or route each row."
- **Act** — "Write auditable outputs — every decision tied to its source."

*Notes.* This is the tutorial's own welcome copy (`components/tutorial/copy.ts`),
so it is the same wording participants will meet in the product. Give a
concrete example: 8 transactions come in; a rule sends the ones over $1000 to
one file and the rest to another. That *is* a pipeline. Everything in the hour
is a variation on it.

**Slide 3 — Why "auditable" is the whole point.**
- "Every output can be traced to its source with complete audit trail."
- If ELSPETH produced an output, you can ask "why?" and get: the source row,
  the transforms applied, the external calls made, the routing decisions, why
  it ended up where it did.
- "This is not optional. This is not best-effort. This is the reason ELSPETH
  exists." — `docs/release/guarantees.md`, The Core Promise

*Notes.* Contrast with the two things people already know: spreadsheets and
scripts (no record of *why*), and LLM workflow builders (easy to author, weak
on evidence). ELSPETH is for the cases where
an auditor, a regulator, or a colleague will ask "why did it do that?" and
silence is not an acceptable answer.

**Slide 4 — Two ways to write the same pipeline.**
- YAML, hand-edited and version-controlled — the operator path.
- The Web Composer — you describe it, an LLM builds it *through tools*, ELSPETH
  validates it. Same plugins, same validator, same runner, same audit trail.
- The LLM proposes changes. ELSPETH records, validates, and gates the
  resulting pipeline (see `docs/release/composer-guide.md`).

*Notes.* Plant the sentence you will return to all hour: **the LLM is not the
authority.** It proposes; you review; ELSPETH validates and records. The
Composer is not a second engine — it checks the pipeline against the same runtime contracts.

---

### Segment 2 — The shell (5–11 min, slides 5–8)

Trainer signs in and opens an empty new session. Narrate the screen top to
bottom. Participants watch; they get their own hands in Segment 3.

**Slide 5 — The screen (annotated screenshot).**
- Header: `ELSPETH` · `Session: …` switcher · `v1 ▾` version selector · `Account`
- Left: the **authoring pane** — the Composer conversation
- Right: the **pipeline artifact** — tabs `Workflow` · `Approvals` · `Spec` · `YAML` · `Checks` · `Run`
- Bottom action bar: `Share inspect link` · `Import YAML` (technical detail only) · `Run pipeline`
- `Checks` shows validation and audit readiness together

*Notes.* Point, name, move on. The six artifact tabs become available as the
pipeline gains content (empty: only `Workflow` and `Run`). The divider drags;
`Hide conversation` gives the graph the whole width.

**Demo (2 min).**
1. `Account`: show the theme control, then `Composer preferences` → `Detail level`.
   Leave both on defaults.
2. Press `?` — the `Keyboard shortcuts` dialog. Mention three: `Ctrl+K` command
   palette, `Ctrl+E` Run pipeline, `Ctrl+/` focus chat input.
3. `Plugin catalog` (toolbar, or `Ctrl+Shift+P`): tabs Sources / Transforms /
   Sinks. "These are the building blocks. You never have to remember their
   names — you describe what you want and the planner picks."

**Slide 6 — One conversation, one planner.**
- Describe the complete outcome or begin with a smaller request.
- **Auto-apply on** is the default; **Approval required** holds changes for
  explicit review. The web UI has no control for this mode and does not
  display it.
- Inspect the applied change or pending proposal, then ask for a revision if needed.
- Continue in the same conversation to change the pipeline.

*Notes.* The LLM authors the structure. ELSPETH validates each proposed
change and keeps the operator in control of what becomes the current pipeline.

**Slide 7 — Three signals in the authoring conversation.**
- A **ribbon**: `Looked up` with the tool name `list_transforms` — it read something; nothing changed
- An **applied change** under **Auto-apply on**, or a **proposal card** with
  `Accept` / `Reject` when approval is required or auto-commit cannot proceed
- On a prompt card such as `Classify step · prompt`, choose `View prompt`, then `Approve`. For an interpretation,
  choose `Acknowledge` or `Change…`. Acknowledge other decisions.

*Notes.* New sessions auto-apply eligible changes, and the transcript labels
each change Composer applies. A session is switched to **Approval required**
only through the session's composer-preferences API
(`PATCH /api/sessions/{session_id}/composer/preferences`,
`trust_mode: "explicit_approve"`). A full-pipeline proposal needs a green
runtime preflight before auto-commit; otherwise it waits for review. Neither path runs the pipeline:
`Run pipeline` remains a separate action. Decision cards can still need a
human response after a change commits.

**Slide 8 — Variant: the first-run tutorial.**
- Every new account starts on it. Five steps: welcome → freeform build → run → audit story → graduation.
- Fixed script: "Scrape these three synthetic project-brief pages and, for each
  page, have an LLM write a short summary of the page. Remove the raw HTML and
  write the rows to a JSON file named project_brief_summaries.json."
- It is the *same* machinery as every real session — its only privilege is a frozen prompt (ADR-031).
- After the brief is sent, the Build step offers only the card decisions the script needs: no chat input, and no `Change…` on the interpretation card.
- `Composer preferences → Reset tutorial` brings it back any time.

*Notes.* Two ways to use it. **(A) Pre-work:** ask participants to complete it
before the session (~10 min, needs the live LLM and network). Then Segment 2
can be shorter and you can reference "the assumption callout you saw". **(B)
Live opener:** run it yourself on a reset account in place of the shell demo —
it hits web scrape, LLM, planner-authored required controls, run, and the audit story in one
pass. Do not do both; do not promise participants a re-run — a completed
tutorial flow is not re-enterable within the same tutorial session.

---

### Segment 3 — Your first pipeline (11–24 min, slides 9–14) — HANDS-ON

Everyone builds the threshold-gate pipeline from `docs/guides/your-first-pipeline.md`
Option B. Trainer builds alongside on the projector, half a step ahead.

**Slide 9 — The task.**
- Input: 8 transactions (`id, name, amount, category`)
- Rule: amount > 1000 → `high_values.csv`; amount ≤ 1000 → `normal.csv`
- Bonus outcome: afterwards, ask "why did Bob's $1500 go to high_values?" and get an answer.

**Slide 10 — Steps (leave this up while they work).**
1. Session switcher → `+ New session` (or `Ctrl+N`).
2. In the chat input: `Upload file` → choose `input.csv`.
3. Paste this prompt:

   > Use the uploaded transactions CSV as the source. Build a pipeline that
   > routes rows with amount > 1000 to a high_values CSV output and all other
   > rows to a normal CSV output. Send rows the gate cannot route to a gate_errors
   > CSV output. Validate it before running.

4. Inspect the graph and versioned change. If asked for field types: `id: int`, `name: str`, `amount: int`, `category: str`.
5. Resolve any pending review cards; accept or reject a pipeline proposal if one remains pending.
6. When `Checks` shows the pipeline is ready to run → `Run pipeline` → confirm the disclosure dialog.

**Slide 11 — Reading a proposal card when one is pending.**
- `Proposed:` followed by a description and the tool name — what it wants to do
- Summary — in your words; `Why:` — its reasoning; `Affects:` — which components
- Before/after diff, and `View arguments (JSON)` if you want the raw form
- `Accept` commits a new pipeline version. `Reject` discards and you can ask for a revision.

*Notes.* Under the default **Auto-apply on** mode, a valid full-pipeline change
may already be committed; use the graph and version history instead of waiting
for a proposal card. **Approval required** always asks for an explicit decision.
Circulate. The common stumbles: (1) someone types before uploading —
ask them to attach the file and clarify the request; (2) a "Source data / Data contract" card
appears — that is Segment 5's topic, tell them to read it and `Acknowledge`;
(3) the disclosure dialog on Run — read it out: "This run leaves the composer
and uses your stored credentials".

**Slide 12 — The graph.**
- `Workflow` tab: one source, one gate, three sinks. Click a node → `<id> config`, `Settings`, `Connections & schema`.
- Node label ends with its state: "passed validation" / "has warnings" / "has validation errors" / "not yet validated"
- `Ctrl+Shift+G` selects `Workflow`. Choose `Fullscreen` for a full-screen view

**Slide 13 — The spec.**
- `Spec` tab: `Sources` / `Nodes` / `Outputs`, each with a one-sentence description
- Routing in plain English: "Reads from", "Then", "Routes", "Rows failing validation"
- Every gate needs `on_error`. Here `gate_errors` keeps the original values of any row the gate cannot route.

*Notes.* The Spec tab is what a reviewer who does not read YAML reads. Point at
the `Routes` line on the gate: `'true' → high_values`, `'false' → output`.

**Slide 14 — The YAML.**
- `YAML` tab: the same pipeline as text. `Copy` / `Download` (`<session>-v<n>.yaml`)
- Sections you will recognise: `sources:`, `gates:`, `sinks:`
- Note the banner: deployment-owned configuration (including the `landscape`
  audit destination) is supplied at run time and is never written here

*Notes.* Put the CLI example's `settings.yaml` side by side for 20 seconds —
it is the same shape. An operator must restore file bindings and supply deployment settings
before running an export from the command line.

---

### Segment 4 — What just happened (24–28 min, slides 15–17)

Short, spoken over their finished runs.

**Slide 15 — The four things ELSPETH did that you did not.**
- **Validated** the resulting pipeline (wiring, route targets, schema compatibility)
- **Recorded** a new version (`v2 ▾` in the header) — every committed change is versioned
- **Gated** the run: `Run pipeline` was disabled until the execution checks passed
- **Wrote the audit trail**: run configuration, every row's path, the gate result per row, output file hashes

**Slide 16 — The Run tab.**
- `Run results`: status, `Source rows`, `Tokens succeeded`, `Tokens failed`, `Audit closure` and `Accounting detail`
- `Outputs`: every artefact with type, name, size, and a short content hash
- `Runs (n)` opens the history drawer

*Notes.* Ask them to preview the two CSVs and count four data rows in each. Then: "The
content hash is how you prove, later, that the file an auditor holds is the
file this run wrote."

**Slide 17 — Two vocabularies you now own.**
- Structure: **source**, **transform**, **gate**, **sink** (the UI says **Output**), **edge** / connection, **node**
- Discard vs quarantine: `discard` sends the row to no output but records it; a production pipeline routes failures to a quarantine sink for review instead
- The word **fork** will mean two things later — a pipeline branch, and forking a chat message. Always say which.

---

### Segment 5 — Adding an LLM (28–38 min, slides 18–22) — HANDS-ON

Same session. Participants ask the planner to add a classification step.

**Slide 18 — The task.**
- Ask for: "Before routing, have an LLM classify each transaction's `category`
  as `retail`, `wholesale` or `corporate` from its name and amount, and write
  the label to a new field `llm_category`. Keep the same routing."
- Inspect the committed change, or accept a pending proposal. Then **do not** run yet — look at the cards.

*Notes.* This is a revision of the current pipeline. Expect a longer planner turn — narrate the `Working on...`
indicator and its `Show details` while they wait.

**Slide 19 — "N decisions the LLM made — acknowledge each".**
- `… step · prompt` — "The LLM wrote the instruction for this step." → `View prompt`, then `Approve`
- `… step · model` — "The LLM picked `<model>`." → `Acknowledge`. Ask in chat to change the model.
- `… step · decision` — a judgement call it made (e.g. how it operationalised "classify")
- `Source data` / `Data contract` — what the pipeline *promises* about its input

*Notes.* This is the heart of the product. Every authored prompt is reviewed by
a human on a card — `Approve` is locked until you have opened `View prompt`
once. Read a prompt aloud. If the planner authored a threshold, scale, or
category boundary you did not specify, a `vague_term` decision card appears:
that is ELSPETH surfacing the judgement so you can `Change…` it. Quote the
tutorial: "The LLM made an assumption here … every assumption is surfaced in
the audit trail, and you can correct it by telling the composer what you meant."

**Slide 20 — The controls the deployment requires.**
- Look at the graph: a **prompt shield** before the LLM and a **content safety**
  check after it. The planner proposed both nodes.
- The deployment requires coverage on every path that carries LLM input or output.
- "Anything fetched from outside is untrusted, and text on a page can be
  written to steer a model." — tutorial shield note

*Notes.* On a deployment where the controls are `required`, an LLM node
that introduces an uncovered path is *rejected*. The planner has to put the
deployment’s chosen control in its proposal. If your deployment has no
shield authorised, the tutorial's caveat is the line to use: "Running an LLM
over fetched content without a shield is always a high-risk decision, not a
default." Either way this is the slide where "the LLM is not the authority"
becomes visible on screen.

**Slide 21 — What you can and cannot set on an LLM node.**
- You set: the prompt, the field the answer is written to, the `Model profile`
- The operator sets: provider, credentials, endpoint, concurrency, timeouts — via a **profile** you pick by name
- You never type an API key into a pipeline. `API keys & secrets` (chat `More actions`) stores them; the pipeline carries a *reference*. On a server-only deployment the panel is read-only: it lists the keys your administrator provisioned and offers no way to add your own

*Notes.* The `Composer: <model>` chip in the app header is the model the
*planner* uses — it is display-only, set by the deployment. The model your
*pipeline* uses is a per-node option, reviewable on the `· model` card.

**Slide 22 — Run it.**
- Clear the cards → check execution readiness in `Checks` → `Run pipeline`
- Run tab: inspect the outputs. They now carry `llm_category`
- Replaying a successful LLM call needs its recorded request and response. A hash alone cannot reproduce the response.

---

### Segment 6 — Advanced shapes (38–47 min, slides 23–27) — TRAINER DEMO

Load pre-built sessions from `Find a session…`. For each: show the `Workflow` tab,
read the `Spec`'s routing lines, name the problem it solves. Two minutes each.

**Slide 23 — The ten structures the planner can author.**
- Linear chains · conditional gates · multiple outputs · **fork and coalesce** ·
  **row union** · multi-source fan-in · **batch aggregation** · **row expansion** · error routing ·
  structured LLM output read downstream
- The user manual lists these ten classes from the Composer parity fixtures.

*Notes.* Do not enumerate on stage; leave the slide up. You are going to show four.

**Slide 24 — Fork + coalesce: two opinions, one row.**
- Problem: two independent LLM reviewers on the same document, merged back into one row
- Graph: gate with `Forks every row to` two branches → an LLM on each → a **coalesce** (`Merges branches`, `Merge policy: require_all`, `merge: nested`)
- Rule of thumb: a coalesce **merges fields**; the row count goes N → 1

*Notes.* Spec tab shows "every row continues to all branches". Mention the
merge policies in one breath — `require_all`, `quorum`, `best_effort` (with a timeout),
`first` — and move on.

**Slide 25 — Row union: A/B without merging.**
- Problem: compare prompt A vs prompt B across the same rows, then judge the *pair*
- Graph: fork → two LLM arms → **row union** → an aggregation that sees both rows
- A row union does **not** merge — it releases both rows, in order, as a correlated pair (N → N); the comparison step downstream does the judging
- Only end-of-source aggregation is allowed after a row union — a count trigger could split a pair

*Notes.* Contrast with slide 24 in one sentence: coalesce when you want one
combined row; row union when the rows must stay separate but travel together.

**Slide 26 — Scope + collector: one document, many pages.**
- Problem: explode a document into pages, process each, then reassemble *that document's* pages
- Graph: an expander (`json_explode` / `line_explode`) **opens a scope**; a **collector** closes it (`Scope`, `Scope opened by`)
- Policy is required, no default: `require_all` (any lost page fails the document) or `best_effort`
- A collector is not an aggregation: membership comes from the engine, not from a count or timer

**Slide 27 — Batch aggregation and the combined example.**
- Aggregation: statistics over a window — `trigger` by count, timeout, or end-of-source; `group_by`
- The finale shape (`examples/document_review_panel`): pages exploded → two reviewers forked *inside* each page → coalesce → collector per document → run-level aggregation
- Everything on this slide is authored by the same planner from a sentence — the vocabulary is the point, not the YAML

*Notes.* If time is short, drop slide 27's demo and just describe it. Close
with: "You will not remember the YAML. Remember the four words — fork,
coalesce, row union, collector — and describe the problem; the planner picks."

---

### Segment 7 — Trust and evidence (47–53 min, slides 28–31) — TRAINER DEMO

**Slide 28 — The Audit panel, before you run.**
- `Checks` → `Audit ready`. Expanded: six rows
- `Validation` · `Plugin trust` · `Provenance` · `Retention` · `LLM interpretations` · `Secrets`
- Each row is `Blocks run` or `Advisory`: "Rows marked 'Blocks run' must be clear before you can run this pipeline; the rest are advisory and do not stop a run."
- `Explain` → "What this pipeline will record" — the audit story in prose, *before* a single row moves

*Notes.* This is the thesis on screen: audit readiness is checked at authoring
time, not discovered afterwards. Open `Explain` and read two sentences of it.

**Slide 29 — When validation fails.**
- Load the broken session. `Checks` → `Validation failed`
- The headline reads `A step has incompatible data: "X".`
- `Suggestion:` underneath; `Technical details` for the raw dump; click the error → jumps to the node in `Workflow`
- Fix it by telling the planner — it can use `explain_validation_error` and propose a repair

*Notes.* Point out the two gates: `Run pipeline` shows its blocker as a plain
line above the button; `Share inspect link` is stricter still (an advisor
checkpoint can allow a run while still blocking completion). Advisory checks
never block Run.

**Slide 30 — Trust tiers: what happens when data is wrong.**
- **Tier 3 — anything from outside** (your CSV, an API, an LLM's reply): zero trust; source validation follows its configured quarantine/discard route so other rows can continue
- **Tier 2 — your rows once a source has validated them**: types are trusted downstream and never coerced; a wrong type there is an upstream bug to fix, and meanwhile it fails that row (at a batch node, the whole batch) through `on_error` rather than stopping the run
- **Tier 1 — ELSPETH's own audit records**: any anomaly stops processing. Silently changing damaged audit data would give an auditor the wrong answer.
- A bad CSV row need not stop the pipeline. A corrupted audit record should stop it immediately. See `docs/guides/data-trust-and-error-handling.md`.

*Notes.* One nuance worth saying: tiers follow the *data flow*, not the plugin.
An LLM in the middle of your graph creates a fresh Tier-3 boundary the moment
the model answers. Source validation uses its configured failure route so other
rows can continue. That includes a row without a column that you promised on a
data-contract card.

**Slide 31 — After the run: what survives, and for how long.**
- Run accounting closes the books: every token reached exactly one terminal outcome, or the run says so (`Audit closure`)
- Deeper questions live outside the browser: `elspeth explain --run "$RUN_ID" --row "$ROW_ID" --database "$DATABASE"` — use the run and Landscape row IDs for the $1500 transaction
- Reproducibility grade: `full_reproducible` (deterministic or seeded) · `replay_reproducible` (external calls, other nondeterminism or I/O)
- "A missing file leaves its recorded hash available." — guarantees §1.4

*Notes.* Be honest about the boundary: the web UI shows accounting, artefacts
and fork/expand lineage frames; the full per-row lineage explorer is the CLI /
MCP surface. Every pipeline with an LLM is REPLAY-grade by construction.

---

### Segment 8 — Getting work out (53–58 min, slides 32–35)

Fast demo; invite participants to try any one thing on their own session.

**Slide 32 — YAML out, YAML in.**
- `YAML` tab → `Copy` / `Download` (`<session>-v<n>.yaml`). Fetching the YAML records the export event
- Enable `Show technical detail` for `Import YAML` in the action bar: paste or choose a file; live `Parsed preview` + `Validation summary` before anything is sent; bind uploaded files for session-bound sources
- Import **replaces** the pipeline — the old one stays in version history

**Slide 33 — Share inspect link.**
- `Share inspect link` → `Share for review` → `Create link` → a `Share URL`
- The reviewer must be signed in; sees a frozen snapshot: graph, YAML, and the six-row audit panel with secrets detail withheld. The original is read-only. The owner can allow importing a copy
- Only available when validation and completion checks pass and no readiness row is in error — "sharing a known-broken state is share-theatre"

**Slide 34 — Versions and forks.**
- `v<n> ▾` → `Composition history` → `Revert to v<n>` (confirm: "Revert pipeline")
- Hover any of *your* messages → pencil `Edit and fork from this message` → edit → `Fork`: a new session branching from that point, provenance recorded
- Sessions persist on their own — nothing to save; `Rename` / `Archive` from the switcher

**Slide 35 — Detail level.**
- `Account` → `Composer preferences` → `Detail level`: `Standard (recommended)` / `Show technical detail`
- Standard: a node shows its essentials; `Advanced settings (N)` collapsed; validation says "All N checks passed."
- Technical: `Advanced settings` pre-opened, `Raw options (JSON)` visible, every check itemised
- "The audit trail is always shown."

*Notes.* Flip it live on the LLM node from Segment 5. The same node, two
depths. Engineers and auditors flip it on; everyone else leaves it off.

---

### Segment 9 — Recap (58–60 min, slides 36–37)

**Slide 36 — What you can now do.**
- Describe a pipeline → inspect the committed change or decide on a pending proposal → acknowledge the LLM's decisions → validate → run → read the evidence
- Four advanced words: **fork + coalesce**, **row union**, **scope + collector**, **aggregation**
- Six audit rows; `Blocks run` vs `Advisory`; three trust tiers
- Out: YAML, review link, versions, message fork, detail level

**Slide 37 — Where next.**
- `Help & documentation` (Account menu)
- `docs/guides/your-first-pipeline.md` — the walkthrough you just did, CLI and browser
- `docs/guides/user-manual.md` — Web Composer section; `docs/guides/troubleshooting.md` — "Web Composer"
- `examples/README.md` — "If You Want to See…" lookup table; every advanced shape has a runnable example
- Pitch, one last time: "Validation and audit are part of the workflow, not after-the-fact diagnostics."

---

## 4. Vocabulary card (hand-out or final slide appendix)

| Say this | Not this | Why |
|----------|----------|-----|
| **Output** (user-facing), sink (pipeline structure) | — | The user's output destination is represented by a sink in YAML and Spec. |
| **validation**, **audit readiness**, validation summary | preflight | The UI groups validation and audit readiness under `Checks`. |
| **proposal card**, **decision card** / approval card, assumption | "interpretation requirement", "staged", "surfaced" | The planner is instructed to describe these to users as cards to review. |
| **audit trail**, the **Audit panel** | Landscape | Landscape is the system's name for the store; say it once, then "audit trail". |
| **pipeline fork** vs **message fork** | "fork" alone | Two different things. |
| **coalesce** = merge fields (N → 1); **row union** = correlated pair, no merge (N → N) | "join" | The Spec tab says `Merges branches` for one and nothing of the kind for the other. |
| `Copy` / `Download` on the YAML tab | "the Export YAML button" | Export is no longer an action-bar button; the palette entry `Export YAML` and `Ctrl+Shift+Y` open the YAML tab. |
| `Blocks run` / `Advisory` | "error" / "warning" | The Audit panel's own badges. |
| **Model profile** | "model settings", "API key" | Users pick a profile by name; the operator owns credentials and endpoints. |

Two deliberate label splits exist and are pinned by a test — do not "fix" them
on slides: the command palette says `Execute pipeline` / `Export YAML` where the
shortcut sheet says `Run pipeline` / `Show YAML`.

---

## 5. Things to verify on the training deployment before delivering

These settings apply to 0.8.22. Confirm them on the deployment you will teach on.

1. **Required controls.** `deploy/aws-ecs/terraform/modules/scenario/locals.tf` defaults both
   `prompt_shield` and `content_safety` to `required` with Bedrock
   implementations. Slide 20 assumes this. On a deployment with `recommend`
   or no implementation, use the override caveat wording instead.
2. **Authorised plugins.** Every web deployment authorises the 18-plugin
   required core, including `batch_stats`, `batch_replicate`, and
   `batch_experiment_compare`. LLM availability still requires a usable profile;
   AWS defaults add optional plugins such as Bedrock controls and Textract.
   Other `batch_*` transforms, `json_explode`, `value_transform`, `type_coerce`,
   and `truncate` require optional authorisation — so Segment 6's pre-built
   sessions must be built with what your deployment allows (use `line_explode` as the scope opener and LLM nodes as
   branch arms). `report_assemble` cannot close a scope: it is
   aggregation-only, and validation refuses it as a collector. A collector
   session therefore needs a batch-aware plugin other than `report_assemble`
   such as the now-required `batch_stats`. Check `Plugin catalog` for the
   chosen plugin's supported placement and options.
3. **Composer coverage.** Build the Segment 6 example sessions against the
   deployment and verify their actual plugin and topology support before class.
4. **Planner turn time.** Time one advanced build on the deployment. If a turn
   exceeds ~90 s, do not build anything live beyond Segment 3.
5. **Tutorial pre-work.** If you choose Option A on slide 8, send the
   instruction at least a day ahead; the tutorial makes live LLM and network
   calls.

---

## 6. Sources consulted (for the slide author)

- `README.md` — purpose and authoring paths
- `docs/release/guarantees.md` — The Core Promise, §1.1–1.4
- `docs/release/composer-guide.md` — narrative framing, completion gestures
- `docs/guides/user-manual.md` §"Web Composer" — authoring, review, execution
- `docs/guides/your-first-pipeline.md` Option B — the Segment 3 lab, verbatim prompt
- `docs/guides/sharing-pipelines.md` — Share inspect link lifecycle
- `docs/guides/troubleshooting.md` §"Web Composer"
- `docs/guides/landscape-mcp-analysis.md`, `docs/runbooks/investigate-routing.md` — Segment 7 "deeper questions"
- `docs/architecture/adr/031-tutorial-is-a-fixed-script-canary.md` — tutorial doctrine
- `docs/architecture/adr/040-composer-runtime-validation-posture.md` — validation surfaces
- `src/elspeth/web/frontend/src/components/tutorial/copy.ts`, `tutorialMachine.ts` — tutorial copy and frozen prompts
- `src/elspeth/web/frontend/src/components/` — `workspace/ArtifactWorkspace.tsx`, `workspace/WorkspaceActionBar.tsx`, `composer/CompletionBar.tsx`, `chat/AcknowledgementCard.tsx`, `chat/ToolCallCard.tsx`, `audit/AuditReadinessPanel.tsx`, `audit/ExplainDialog.tsx`, `settings/ComposerPreferencesPanel.tsx`, `inspector/OptionRows.tsx`, `common/ShortcutsHelp.tsx`, `sidebar/ImportYamlModal.tsx`, `chat/MessageBubble.tsx` — every UI string quoted above
- `src/elspeth/web/frontend/src/lib/validationHumaniser.ts` — the plain-English error headlines
- `src/elspeth/web/composer/required_controls.py`, `src/elspeth/web/plugin_policy/compiler.py`, `deploy/aws-ecs/terraform/modules/scenario/locals.tf` — required controls and the web plugin set
- `src/elspeth/web/composer/skills/pipeline_capabilities.md`, `pipeline_composer.md` — what the planner can author; the five review kinds
- `src/elspeth/core/landscape/reproducibility.py` — reproducibility grades
- `examples/README.md`, `examples/AGENTS.md`, `examples/{threshold_gate,fork_coalesce,row_union_ab_experiment,scope_collector,document_review_panel}/` — the shape ladder
