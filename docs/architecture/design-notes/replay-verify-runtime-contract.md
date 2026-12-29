# Replay and verify runtime contract

Status: implementation contract for K056 (2026-09-24). The operator selected
**wire** for both modes. This note defines what a mode-aware run must prove;
acceptance remains subject to executable evidence.

## Invocation and audit authority

`run_mode` is an invocation setting. `live` retains current behavior. `replay`
uses the recorded source rows and external responses of `replay_from`, executes
the pipeline's pure computation, and publishes no configured sink effect.
`verify` reads current source data and makes the configured external calls,
compares their complete semantic results with `replay_from`, and publishes no
configured sink effect. Both modes may write their **new** Landscape audit run
and retained audit payloads; those writes are required to explain the result.
They may not silently write to a pipeline sink, export sink, tracer, probe, or
telemetry destination. An explicitly isolated side effect would require a
separate, auditable setting; no such setting is implied by `verify`.

The source run is opened read-only before any plugin lifecycle hook or
external effect. It must exist in the selected Landscape and have status
`completed`, `completed_with_failures`, or `empty`. A run with failures is
admitted only when every source ended, either `exhausted` or `cut_short`, and
its rows, quarantine decisions, and required call evidence are complete. If a
source of the recorded run was not read to its end, replay stops at the same
place for the same reason, and verify reports a source that ends otherwise.
Interrupted runs are
refused. A missing or purged payload, invalid hash,
ambiguous call, or changed graph/plugin implementation is a refusal, never a
reason to fall through to a live call. The mode and source run ID are recorded
on the new run; every replayed or compared call must have queryable lineage
to the source call. `settings_json` alone records intent and does not prove
that the runtime honored it.

Compatibility is checked against the source graph, plugin implementation
identity, canonical version, source field contract, and execution-affecting
settings. Invocation-only fields (`run_mode` and `replay_from`) are excluded
from config equivalence. A plugin that cannot declare and satisfy an exact
mode contract is refused before construction or `on_start`. Only registered
system plugins are admitted. A refusal never switches the run to `live`.

An HTTP response whose exact request URL contains a sensitive query value
cannot be reconstructed from the redacted audit URL. Live execution still
records its safe audit view; replay refuses that source call without network
contact because retaining the raw URL would expose the value and substituting
its fingerprint would change the observable response request URL.

## External calls

Each recorded call is bound to the source run, source node or operation,
call type, canonical request hash, and occurrence within that parent. Source
request and response payloads needed by transforms are checked before plugin
lifecycle starts. Repeated source and runtime-preflight operations carry a
durable occurrence index. Ambiguous parents fail closed. Two nodes may issue
identical requests, and timestamp order alone does not identify the intended
response. Replay consumes each matched occurrence once,
reconstructs the same runtime return type from retained response data, and
records a new audit call with the source-call relationship. It refuses an
original error unless the adapter can reconstruct the same classified error.
Unmatched current calls and unconsumed source calls are run failures.

A row can fail before it sends a request, for example when its host name does
not resolve. Such a row has no call, so the adapter records the kind of failure
in the row's node state. Replay repeats that recorded failure without a lookup.
Verify repeats the live steps up to the one that failed and compares the kind
of failure; it sends no request. If the kind differs, or the step works now, the
row fails with that outcome and counts as a mismatch. The run goes on with the
other rows and fails at the end, as for a call that differs. The two node states
of the row hold the difference, because there is no call to compare. A source
row with neither the request nor such a failure is incomplete audit evidence and
stops the run.

A recorded failure must also agree with the calls of its row. A paginated row
records the pages it delivered, and must have one call for each. If a call is
missing or there is one too many, the evidence is incomplete and the run stops.

Verify compares calls and the failures described here. At the end of the run
it also compares the status and ordered output of each deterministic step
for each source row and branch. It pairs retries by position within the last
claim, excluding work superseded on resume. Steps with any other determinism
class are excluded from this step comparison.

When a changed route skips a recorded call and sink evidence agrees, verify
reports “unconsumed source calls” before comparing steps. This incomplete
call history has no step verdict. For settled calls, verify reports any
call and row differences first, followed by sink and step differences.
At merges and collector releases the comparison uses the canonical row
data. A different field order or contract alone leaves that value unchanged.
If differing references require a payload that is unavailable, verify
reports that it cannot compare the step.

A row can also fail while it follows a redirect. The first request then has a
call, which keeps the redirect answer, each later request and the failure which
ended the chain. A refused target has the kind of refusal in `url_refusal`.
Replay repeats the chain and its failure from that record.
If the address of a redirect contains user information or a query value which the
audit replaces, the record has no exact copy of it. Replay refuses that call, also
when the source row succeeded.

A body can be refused while it is read, for example because it is too large. The
call then records the reason, the bytes counted in `refused_body_size` and an
exceeded limit in `body_limit`. Replay rebuilds the refusal from these fields and
the recorded response, which must agree.

A paginated row can stop because its pages took too long. That decision belongs
to the clock of the source run. Replay and verify stop at the page where the
source run stopped, and do not apply the limit themselves: their own speed says
nothing about the recorded pages, and there is no later page to compare. In
verify each request keeps its own time limit. If the last page differs now, the
row still stops there and counts as a mismatch.

Other rows end with `retry_timeout` or `poll_timeout`. Where the live run
compares its clock with such a limit, replay and verify ask whether the same
attempt of the source row made another call. If it did, they go on. If it did
not, and one of these two reasons is recorded, the row ends there, and the
reason which it gives, with the recorded elapsed time, must be the recorded one.
Otherwise the run stops, unless verify has already found that a call of this row
differs: the row then counts as a mismatch. Verify still pauses between its
requests, but the pause decides nothing.

An `llm` row with several queries whose time runs out after a rejected answer
gives the reason of that answer instead. Replay and verify apply the same rule
to it.

The search pattern and the template of a row run in worker processes with a time
limit of their own, and make no call. If such a limit, or the loss of the
template worker, is the recorded failure of an attempt which made no further
call, replay and verify repeat it and do not run the pattern or the template. If
the source row met the limit of its search pattern, the pattern has no time limit
now, because the same work ended in the source run. In verify an earlier node can
give the row another content; the limit then applies as in a live run. A template
keeps its limits in each mode: if its worker is too slow or is lost now, and was
not in the source run, the run stops.

The run writes each call together with the publication of its payloads. Before
the first row, replay and verify check that each published call is still
recorded, so that a missing last call cannot look like the end of the row.

Verify makes its live call only after explicit mode admission, records the
actual result, compares it with the corresponding source call, and durably
records match, mismatch, missing-recording, or unverifiable evidence. A
mismatch, missing recording, missing payload, or unconsumed source call makes
the verify run fail and produces a nonzero CLI result. `CallModeSession.verify_call`
is the single authority for call comparisons.
Comparisons are exact by default. Narrow adapter-specific identities, such as
Azure managed-identity Authorization rotation, compare all execution-relevant
non-authentication fields and record the current credential fingerprint
separately; they never claim that a source-run credential was reacquired.
There is no general ignored-path setting. Verification excludes generated LLM
`id` and `created` fields and HTTP Date. For OpenAI-compatible POST
`/chat/completions` responses with a choices array, the parsed body is compared
without those two fields; its raw wire bytes, body size, and Content-Length are
excluded from the comparison because they change with the generated fields.
The full response remains recorded in each run. Other response fields remain
material to the verdict.

## Sources, sinks, and preflight

Replay reconstructs source rows, source identity, field resolution, row order,
validation/quarantine outcomes, and payload hashes from the source run. It
does not call the configured source's `on_start`, `load`, or cleanup hooks.
Verify may use the live source only after admission and compares the source
row stream and contract against the source run before transform processing.
The source comparison includes empty and quarantined streams.

Replay reads only retained payloads named by the source-run audit. A computed
transform output may be stored in the new audit run only when its hash is an
explicitly audited source-run output reference and its retained bytes match.
Live PDF runs record renderer identity and a typed render receipt so
replay can restore pages without launching a worker. Missing evidence
causes refusal. Verify pre-admits a source's retained call before
credential acquisition, SDK construction, DNS, or transport where the source
has such effects, then records a durable comparison for the actual call.

Both modes compute proposed sink effects and compare their sink-boundary node,
member identities, dispositions, and canonical member payload hashes with the
source run. This proves parity at the sink boundary; it does not claim parity
of bytes that a sink would serialize or publish. They do not call sink `on_start`, `inspect_effect`,
`prepare_effect`, `commit_effect`, `flush`, `on_complete`, or `close` against
the configured destination. A virtual sink adapter must cover ordinary,
diversion, and error sinks. The final comparison checks for extra **and**
missing members. Audit export is a separate sink effect and is refused unless
the run explicitly configures a safe isolated target in a future contract.

CLI and programmatic admission happens before output-directory creation,
remote secret resolution, dependency runs,
collection probes, plugin construction, plugin lifecycle, and tracing or
telemetry startup. Nested dependencies require their own mode-bound source
runs; absent that binding, the parent invocation is refused. Runtime call
boundaries also check mode, since preflight cannot make a newly added SDK path
safe by assumption. A refusal identifies the unsupported capability and
performs no live provider or sink effect.

Remote Key Vault resolution, dependency runs, collection probes,
commencement gates, audit export, and remote telemetry are currently refused
for both non-live modes. Both require `concurrency.max_workers: 1`. An LLM
transform with two or more queries must also use an effective `pool_size` of
one. Concurrent query transports and completions share the same row's call
indices and can interleave differently on each run. Admission rejects these
configurations before provider preflight. An admitted adapter
refuses a source run whose audit lacks the transport bytes,
error category, renderer receipt, or unambiguous parent identity it needs.

## Acceptance evidence

An end-to-end replay of a retained run must reproduce source rows and
computed sink-effect evidence with provider and sink spies that fail on any
contact. A nonexistent `replay_from`, purged payload, graph drift, duplicate
request from two nodes, original error, and unsupported SDK plugin must each
refuse before live egress. Verify needs durable exact-match and mismatch
examples; a mismatch must change the terminal run and CLI verdict. Each sink
class needs a negative-control target proving no file, database, or remote
write in either mode. The broad Python and PostgreSQL gates are required for
release integration because the implementation touches shared runtime and
Landscape persistence.
