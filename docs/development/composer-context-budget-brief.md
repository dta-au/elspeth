# Composer context budget: investigation and build brief

This is a self-contained prompt for an agent session. Paste it as the opening
instruction. It assumes the composer performance remediation branch
(`docs/development/composer-performance-remediation.md`) has landed on main,
so the per-component request byte split from fix 4A is being recorded.

## Design, as built

The design that answers Phase 2 is
[the Composer context budget design](https://github.com/dta-au/elspeth/blob/1d8a1e0defa7bfb95927cda0c940351f9598ca1c/docs/superpowers/specs/2026-11-09-composer-context-budget-design.md),
built for 0.8.13. Before each compose-loop and planner provider call (the
escape hatch included), a pure budgeter in
`src/elspeth/web/composer/context_budget.py` sheds context to fit two
ceilings, records what it shed on the call record (`context_budget`), or
refuses with `context_budget_exceeded` before any provider call.

Advisor requests (hints, the EARLY/END checkpoints, abandonment review) show
the earlier turns of their visible transcript by age, on every request,
whatever its size (`AdvisorVisibleTranscript.by_age` in
`src/elspeth/web/composer/advisor_transcript.py`, applied once in
`AdvisorCheckpointOwner._call_advisor_with_audit_body`). A turn starts at each
human request. This turn goes whole. The previous three turns go as the
request and the reply the user was shown (the turn's last published composer
reply, prose only). Older turns go as the request only, newest first, as one
unbroken run within 8,000 tokens at 3.0 bytes per token; a request over 2,000
characters goes as its first 1,500 and last 500 characters with one fixed mark
between and a server-written `shortened` field. Tool calls, tool results, call
metadata and backend events of earlier turns are never sent. The sent
transcript carries the counts (`earlier_turns_shown_by_age`), one availability
gap per kind of omission, and a header stating the counts. With no earlier
turn the request is unchanged.

The request is then priced (`estimate_advisor_prompt_tokens`), measured as the
call record measures it (`request_byte_split.total_bytes`): from the newest
successful earlier call with the Advisor's model and no tools (its prompt
tokens plus added bytes at 3.0, or scaled down) that is at least half the
request's size (a smaller one, such as an auto-title call, is passed over),
else from this turn's
budgeted compose-loop call (its bytes per token), else at 3.0 bytes per token.
Only an estimate from a real call can leave more out: when it is over
`composer_context_max_prompt_tokens`, older requests go, oldest first, then the
previous three turns, oldest first. The estimate decides what is left out,
never whether the request goes: a checkpoint or hint still over the limit with
nothing left to leave out is sent, as the compose loop and the planner send
(`on_over_estimate="send"`), and the provider judges its own limit. The sent
transcript records the estimate, its source, the limit and `over_estimate`
(`request_size`, beside the counts of a transcript shaped by age, or at the top
of a first-turn transcript whose estimate is over the limit). The byte ceiling
is not applied. A request the provider rejects for length ends as a
`context_length_exceeded` request rejection, whose blocker suggests a new
session or a shorter request. Publication, abandonment and repair bindings are
taken on the complete transcript before the reduction. The Advisor call record
carries no `context_budget`, so it never becomes the compose loop's shed state.

Settings (`WebSettings`, `src/elspeth/web/config.py`):

| Setting | Environment variable | Default |
|---|---|---|
| `composer_context_max_prompt_tokens` | `ELSPETH_WEB__COMPOSER_CONTEXT_MAX_PROMPT_TOKENS` | none; required |
| `composer_context_shed_above` | `ELSPETH_WEB__COMPOSER_CONTEXT_SHED_ABOVE` | `0.85` |
| `composer_context_shed_to` | `ELSPETH_WEB__COMPOSER_CONTEXT_SHED_TO` | `0.60` |
| `composer_planner_max_request_bytes` | `ELSPETH_WEB__COMPOSER_PLANNER_MAX_REQUEST_BYTES` | 960 KiB (was 2 MiB); now also bounds the compose loop |

Only earlier turns are shed. Shed order, oldest first within each: prior
assistant prose, escape-hatch transcript events of earlier turns, prior user
requests. Nothing from the turn in progress is shed, stubbed or truncated: its
request, every tool round of the turn (not only the latest) and the
escape-hatch transcript's events of this turn are always sent whole. With
every earlier turn left out, a request still over the token setting is sent
and recorded `over_estimate`; one over the byte maximum is refused. Both
ceilings are judged on the request as sent (canonical JSON of its messages
and tools, so tool-call arguments and thinking blocks count; they are never
shed). Tokens
use the newest usable same-model, same-dialect provider count in the exchange:
`min(wire bytes - authored bytes + ceil(authored bytes / 3), anchor tokens + wire bytes - shared protected bytes)`
when an anchor is usable; without one, only the first arm applies. Authored
bytes include the shipped skill core, owned tools, catalogue and
producer-labelled nominal schema references in protected messages. Other
bytes cost one token each. Separately reported cache statistics are already
included in provider prompt totals and are not added again. Historical
measured ratios are only diagnostic. The byte-based release threshold prevents
shed/restore oscillation but does not prevent additional shedding on every growing turn
when the conservative low mark is unreachable. See the design spec for the
provider-usage assumptions and the measured tokenizer margin.

Not done: the Phase 1 records investigation below, and its acceptance
evidence (replaying the affected users' failing sessions through the new
policy), were not carried out. The design bounds the four growth paths its
spec lists instead of the one a records investigation might single out; the
advisor's transcript, a fifth, is bounded separately (above). No live
provider run has exercised the budget.

---

## Prompt

You are working in `dta-au/elspeth` on a fresh branch from main. Read
`AGENTS.md` and `CONTRIBUTING.md § Whole-tree gates` before writing code. Use
the canonical scripts (`scripts/branch-safety-check.sh`,
`scripts/full-suite-gate.sh`) rather than raw git or pytest chains, run every
gate as `gate > log 2>&1; echo exit=$?` and never pipe a gate through `tail`.
Do not use `git stash`. Commit and push each landed step on your branch.

### The problem

A real Web Composer user regularly hits a context limit in long sessions. We
do not yet know which limit. There are three candidates and they have
different owners:

1. **Server-side request byte ceiling.** `pipeline_planner.py` measures the
   canonical JSON of `{"messages", "tools"}` before every provider call and
   raises `PipelinePlannerError(code="REQUEST_BYTES_EXHAUSTED")` when it
   exceeds `composer_planner_max_request_bytes` (`web/config.py`, default
   2 MiB). This refusal happens before any provider call.
2. **Provider context window.** The provider rejects the request; the
   composer records the reason as `context_length_exceeded`
   (`composer/provider_errors.py`).
3. **Planner turn or repair budget.** `ComposerConvergenceError` with
   `budget_exhausted`, or `REPAIR_EXHAUSTED`. This is not a context-size
   limit, but a user describes all three the same way, so rule it out
   explicitly.

The maintainer reports cases 1 and 2 both occur: some sessions are refused
at the 2 MiB cap before reaching the gateway, others reach the gateway and
are rejected with "too many tokens". Treat them as two symptoms of one
unbounded growth, not two problems. The arithmetic says why: at the measured
ratio of about 4.3 bytes per prompt token, 2 MiB is roughly 490,000 tokens,
far past the window of every planner model in use, so the byte cap can only
be the first thing hit when the growth is concentrated in bytes the provider
would tokenize cheaply (large JSON tool results, the hatch transcript) or when
the request outgrows the window and the cap in the same step. Phase 1 must
explain, per failing session, which symptom fired and why that one fired
first. Case 3 is a planner brief defect and out of scope here; rule it out
and move on.

Note the escape hatch is engaged by `MALFORMED_RESPONSE`, `REPAIR_EXHAUSTED`
and candidate-rejection exhaustion, not by provider errors, so a
context-length rejection does not itself trigger the hatch. If a session
shows a gateway rejection followed by a 2 MiB refusal, find the step that
grew the request between them rather than assuming the hatch did it.

### What is already measured (ground truth, 2026-11-09)

Second planner call of a tutorial compose run, from the recorded
`request_byte_split` in the `tool_calls` envelope of `chat_messages`:

| Component | Bytes |
|---|---|
| Rendered skill (system message) | 136,047 |
| Catalog reference block (user 1: authoring aids + schema evidence) | 41,705 |
| Tool definitions | 38,149 |
| Provider request (user 2: intent, state, conversation context) | 3,226 |
| Within-run continuation (8 messages) | 55,379 |
| Total | 274,506 |

Provider usage for that call: 64,374 prompt tokens, 49,664 served from the
prefix cache. The first call of the run: 49,776 prompt tokens, none cached.
So in a two-turn session the fixed prefix is about 79% of bytes and the
conversation history is about 1%. A long session is different: the
conversation projection has no bound and the escape hatch sends the whole
session transcript. Those are the growth paths to confirm, not assume.

### Phase 1: identify the limit from the affected user's records

Do this before any design. Every claim below must come with the query and its
raw output. The relevant persistence:

- `chat_messages.tool_calls` (sessions store) carries the composer LLM call
  envelopes: `request_byte_split`, `prompt_tokens`, `cached_prompt_tokens`,
  `finish_reason`, `error_class`, `error_message`, `planner_call_ordinal`,
  `messages_hash`. The public field list is `_LLM_CALL_PUBLIC_AUDIT_FIELDS`
  in `composer/audit.py`.
- `token_usage_ledger` (sessions store) has one row per provider call with
  `source='composer'`, `session_id`, `prompt_tokens`, `cached_prompt_tokens`.
- `composer_async_operations.failure_code` and `result_json` hold the
  operation-level disposition; `composition_rejection_events` and
  `proposal_events` hold the planner-level ones.

Steps:

1. Get the affected sessions from the maintainer (session ids or the user's
   identity id). For each, pull every composer call in order and tabulate
   `planner_call_ordinal`, `prompt_tokens`, `cached_prompt_tokens`,
   `request_byte_split.total_bytes`, each `message_bytes` entry, `tools_bytes`,
   `error_class`, `error_message`. Write the table to a file under
   `docs/development/evidence/` (confirm with `git check-ignore -v` that the
   path is tracked).
2. Classify each failure. Look for `REQUEST_BYTES_EXHAUSTED` in
   `composer_async_operations.failure_code` and in the operation's result
   JSON; look for `context_length_exceeded` in the call records (note the
   byte-cap refusal produces no call record, because no call was made, so
   the operation row is the only evidence for it); look for
   `budget_exhausted` and `REPAIR_EXHAUSTED`. For every failing operation
   state which symptom fired, the turn number, the last recorded
   `prompt_tokens`, and the request byte total at the refusal. Separate the
   sessions that hit the byte cap from those rejected by the gateway and
   compare their component profiles: the hypothesis to test is that
   byte-cap sessions carry large low-token-density JSON (tool results,
   schema evidence, transcript) and gateway-rejected sessions carry prose
   history.
3. Attribute the growth. From the `message_bytes` series across the session's
   calls, say which message index grows: the user-2 provider request
   (conversation context), the continuation tail, the reference block, or the
   hatch transcript message. Plot nothing; a table of bytes per call per
   component is the deliverable.
4. Check the configured ceiling and model. Record the deployment's
   `composer_planner_max_request_bytes`, the planner model, its context
   window, and the escape hatch model. Compute the bytes-per-token ratio from
   the recorded pairs so the byte ceiling can be related to the window.
5. Read the growth paths in code and confirm or refute each as the cause:
   - `planning_application.py::_freeform_planner_conversation_context`:
     preserves every authenticated prior user request and every non-empty
     assistant message with no bound. `additional_prior_user_requests_omitted`
     exists on `PlannerConversationContext` but nothing ever sets it.
   - `pipeline_planner.py::_engage_escape_hatch`: replaces the message list
     with the request plus the complete same-session visible transcript
     (`transcript.provider_json`).
   - The within-run continuation: tool round trips accumulate in `messages`
     until the run converges or the turn budget ends.
   - Schema evidence and discovery digest ceilings in
     `planner_authoring_aids.py` (96, 48, 28, 8, 8 KiB): confirm they hold
     in the affected sessions.
6. Report Phase 1 to the maintainer before building. Name the limit, the
   growing component, and the turn at which it fails. If the limit is the
   turn or repair budget, stop: that is a planner brief defect and a
   different ticket.

### Phase 2: design, under these constraints

The constraints are not negotiable; they come from the composer invariants
and the audit model.

- **The planner does the job.** Context policy is server-side redaction of
  what is sent, which is permitted. It must never author pipeline structure
  or paraphrase user authority. No template summary of prior requests, no
  server-written recap. An LLM-produced summary is an extra provider call on
  the latency chokepoint and gets per-transition provider-call scrutiny; do
  not add one without the maintainer's ruling.
- **No tutorial-special path.** Whatever bound applies, applies to every
  session.
- **Derivable state, not held state.** Whether the context is in a reduced
  mode must be a pure function of the persisted history and a recorded
  policy (hash the policy parameters into `planner_policy_hash` or a sibling
  field). A per-process flag or a cache deciding what the model sees is
  forbidden; the recorded `messages_hash` must be reproducible from stored
  facts.
- **Every omission is recorded.** If prior messages are dropped, record the
  history indices dropped, not just a count. Populate
  `additional_prior_user_requests_omitted` and add the index list to the
  conversation context dict; it is part of the audit envelope.
- **Order of sacrifice.** Drop assistant prose before user requests;
  assistant messages are model synthesis, user requests are authority. The
  existing docstring is right that a fresh-looking build instruction can
  depend on an earlier restriction, so a dropped user request must be
  visible in the audit record and, if the planner then asks about it, the
  user must be able to restate it.
- **Thresholds in tokens, from provider usage.** `prompt_tokens` is in the
  ledger; bytes-to-tokens shifts with JSON density. The byte ceiling stays
  as the outer guard, but it must be made consistent with the planner
  model's window: a user should be refused by ELSPETH, with an actionable
  message and an audit record, before the gateway refuses them with "too
  many tokens". Propose a per-model token budget (window minus the
  completion allowance `composer_planner_max_completion_tokens` minus a
  margin) and derive the byte guard from it with the measured ratio, or
  justify keeping a fixed byte number. Either way the refusal must name the
  component that overflowed, from the byte split, not just the total.
- **Both symptoms must disappear together.** Acceptance is a replay of
  every failing session in the Phase 1 evidence showing the new policy
  keeps each call under the token budget and the byte guard, with the
  omissions recorded. A fix that moves sessions from one symptom to the
  other is not a fix.
- **The fixed prefix stays byte-identical across calls.** The skill,
  reference block and tool definitions are three quarters of the prompt and
  are served from cache on every call after the first. Any policy that
  alters them per turn defeats the cache and costs more than it saves. If
  the skill size itself must come down, that is a planner brief edit with
  its own `composer_skill_hash` change, reviewed separately.
- **Hysteresis is the stabiliser, not the policy.** If the policy reduces
  context above a high-water mark, it must stay reduced until a low-water
  mark so consecutive turns do not alternate between shapes. Both marks are
  policy parameters and part of the recorded policy hash. Hysteresis adds
  nothing to the within-run continuation (there is no later turn to flip
  back on); apply it only to cross-turn history.
- **Backwards compatibility.** 0.8.5+ rules apply: existing sessions must
  keep working; a session that is already over the new low-water mark enters
  reduced mode on its next turn with the omissions recorded.

Write the design as a short section in this file (under "Design, as built")
and get the maintainer's ruling on: the two marks, the order of sacrifice,
whether the escape hatch's full transcript is also bounded, and whether the
default `composer_planner_max_request_bytes` changes.

### Phase 3: build

Likely shape, to be confirmed by Phase 1:

1. A pure function in `planning_application.py` that takes the full history
   plus the policy and returns the `PlannerConversationContext` with
   omissions recorded. Unit tests over synthetic histories: below the low
   mark nothing is dropped; crossing the high mark drops assistant prose
   first, then oldest user requests; once reduced, a history just under the
   high mark stays reduced; omitted indices are exact; the same history and
   policy always produce the same context (hash equality).
2. Policy parameters on `WebSettings` with strict types and sane defaults,
   surfaced in the settings-to-runtime contract (see the
   `config-contracts-guide` skill; `python -m scripts.check_contracts` is the
   census).
3. Record the policy hash and omitted indices on the call record and in the
   `tool_calls` envelope; extend `_LLM_CALL_PUBLIC_AUDIT_FIELDS` if a new
   field is added, and update every consumer the whole-tree gates pin.
4. If Phase 1 implicates the escape hatch transcript, bound it the same way
   with the same recording, and state the compatibility decision.
5. Frontend: when an operation fails with `REQUEST_BYTES_EXHAUSTED` or
   `context_length_exceeded`, the user must see an actionable message
   naming the cause and the recourse (start a new session, shorten the
   request). Today the user reports these as "hitting a limit", which
   means neither surface is telling them what happened. Check
   `frontend/src/types/index.ts` for the existing error shapes before
   adding one, and make the two cases distinguishable to the user and in
   the audit record.

### Phase 4: verify

- Scoped tests for every touched module, then `tests/unit/web/composer/`
  and `tests/unit/web/sessions/`.
- Whole-tree gates whose scanned inputs could change: the architecture
  suite (`tests/unit/architecture/ -n 3`, about 50 minutes), the reviewed
  writer and full-source pins, the terminal SQL namespace grammar if any
  `SessionServiceImpl` header changed, and `python -m scripts.check_contracts`.
- Keyless lint corpus before and after
  (`ELSPETH_JUDGE_METADATA_SIGNATURE_VERIFY_MODE=shape-only-when-key-missing
  .venv/bin/elspeth-lints check --rules all --root src/elspeth`); compare with
  line numbers normalised (`sed 's/:[0-9][0-9]*:[0-9][0-9]*:/::/' | sort`)
  and account for every added or removed finding. Do not hand-edit signed
  allowlist entries; stage them for the operator.
- Replay the affected user's history through the new projection function
  offline and show the turn at which reduced mode engages and what is
  omitted. This is the acceptance evidence; include the table.
- A compose smoke run on the tutorial to show the two-turn case is
  unchanged: same call count, prefix cache still hit on the second call.
- Full `pytest tests/` and the `testcontainer` suites before merge, on the
  maintainer's runners.

### Reporting

Write findings to files under `docs/development/` and return paths with a
short summary. Report test results only from exit codes you read. State what
you did not run and why. Flag the maintainer rulings you need before
continuing rather than choosing silently.
