# What ELSPETH Guarantees

> **LAYERED ASSURANCE APPENDIX — RC-3 contract language with RC-5.2, RC-6, and AWS ECS context.**
> §1 through §6 build on the RC-3 guarantees as originally drafted (3 March 2026) because downstream engineering and audit references cite that wording. §7 has been amended to reflect that the **no-multi-user / no-access-control** disclaimer is no longer true as of RC-4 and RC-5. §11 through §14 document RC-5.2 guarantees for authentication, secret references, multi-user sessions, and composer authoring. §15 documents RC-6 guarantees for multi-source execution and durable token scheduling; §7.1's "single-threaded in RC-3" statement is amended to scope it to RC-3 history. §16 adds the 0.7.1 AWS ECS operator-telemetry authority and outage boundary. §1.2, §11 and §13 carry 0.8.0 amendments covering the two-axis terminal model, the five-provider identity surface, and the session principal key. Read this as a versioned assurance appendix, not as marketing copy.

**Versions:** RC-3 (§1–§10) + RC-5.2 additions (§11–§14) + RC-6 additions (§15) + AWS ECS operator telemetry (§16) + 0.7.0 context + 0.8.0 amendments (§1.2, §11, §13)
**Original date:** 3 March 2026 (§1–§10)
**Refreshed:** 19 May 2026 (§7 amendment; §11–§14 additions); 10 June 2026 (§7.1 amendment; §15 addition); 8 July 2026 (0.7.0 context refresh); 13 July 2026 (§16 addition); 7 September 2026 (§11 amendment); 8 September 2026 (§1.2 amendment; §13.1, §10 and §4.2 corrections)
**Audience:** Users, integrators, auditors, and assurance staff evaluating contractual claims
**Register:** Technical / contractual

## Document scope

This document defines the promises ELSPETH makes to its users and to anyone evaluating the audit trail. These are not aspirational features — they are assurance guarantees that the system must uphold. A violation of any clause here is a release-blocking bug.

**Known exceptions in 0.8.22:** This document is the standard ELSPETH is held to. Release 0.8.22 does not yet meet every promise in full. The known exceptions are tracked as bugs, and the promises stay in force until the code meets them.

**Premise:** Every promise in this document assumes that the installed code is the released code. ELSPETH cannot assure anything about an installation whose code has been changed, including what its audit record says was or was not done. Protecting the installed code is the deployment's task ([shared responsibility](../security-assurance/03-shared-responsibility-matrix.md)).

This document is **not** a roadmap, a feature list, or a marketing surface. For
the inventory of what has shipped, see the root [`CHANGELOG.md`](../../CHANGELOG.md).
For the high-level capability and assurance posture, see
the [project overview](../../README.md).

---

## The Core Promise

**Every output can be traced to its source with complete audit trail.**

If ELSPETH produced an output, you can ask "why?" and get a complete answer:
- What source row it came from
- What transforms were applied
- What external calls were made
- What routing decisions occurred
- Why it ended up where it did

This is not optional. This is not best-effort. This is the reason ELSPETH exists.

**Not yet met in 0.8.22:** A single explanation can leave out earlier steps and calls. Sections 1.1 and 4.1 describe what the record contains.

---

## 1. AUDIT GUARANTEES

### 1.1 Complete Lineage

**Promise:** For any output token, `explain(query, data_flow, run_id, token_id=...)` returns:

| Component | Guarantee |
|-----------|-----------|
| Source row | Original data as received, with hash |
| Transform chain | Every transform that touched this data |
| Input/output hashes | Cryptographic proof of data at each boundary |
| External calls | Full request/response for LLM/HTTP calls |
| Routing decisions | Why data went where it went |
| Terminal state | Final disposition (completed, routed, failed, etc.) |

**Not yet met in 0.8.22:** The CSV source stores and hashes the row after conversion. In a numeric column, `5.0` and `007` can appear as `5` and `7`.

**Not yet met in 0.8.22:** When a merge feeds an output directly, `explain()` shows the output step for the merged token. The merge step is on the parent tokens and earlier routing decisions stay with the tokens that took those routes.

**Not yet met in 0.8.22:** for a token made by a fork, a merge or a split, `explain()` names the parent tokens but does not repeat their transforms and calls: ask for each parent. Calls are returned with the hashes and storage references of request and response, not with their text, and the calls of the source are not included.

`query` and `data_flow` are the `QueryRepository` and `DataFlowRepository` exposed by `RecorderFactory` (the construction point for the Landscape repositories adopted in the RC-3.3 repository decomposition). In practice a caller writes `from elspeth.core.landscape import explain` and passes `factory.query` and `factory.data_flow`.

### 1.2 No Silent Drops

**Promise:** Every row that enters the system has a recorded outcome.

| Possible Outcomes | Meaning |
|-------------------|---------|
| COMPLETED | Reached output sink successfully |
| ROUTED | Sent to named sink by gate |
| FORKED | Split into child tokens (parent token) |
| CONSUMED_IN_BATCH | Aggregated into batch |
| COALESCED | Merged in join operation |
| QUARANTINED | Failed validation, stored for investigation |
| FAILED | Processing failed, not recoverable |
| EXPANDED | Parent token for deaggregation (1→N expansion) |

**What this means:** You will never ask "what happened to row 42?" and get silence. The system recorded what happened.

> **§1.2 amendment (0.8.0, 8 September 2026):** the outcome names above remain
> accurate as a description of the RC-3 outcome vocabulary. As of ADR-019
> (accepted 4 May 2026) the recorded outcome is a two-axis value, and
> `explain()` returns it as a `TokenOutcome` rather than a string. The
> **lifecycle** axis `TerminalOutcome` has three values — `success`, `failure`
> and `transient`. The **provenance** axis `TerminalPath` has sixteen —
> `default_flow`, `gate_routed`, `gate_discarded`, `gate_error_discarded`,
> `on_error_routed`, `filter_dropped`, `coalesced`, `unrouted`,
> `quarantined_at_source`, `sink_fallback_to_failsink`, `sink_discarded`,
> `fork_parent`, `expand_parent`, `batch_consumed`, `buffered` and `abandoned`
> (`src/elspeth/contracts/enums.py`). A row's outcome is the legal
> `(outcome, path)` pair; `buffered` and `abandoned` are the two non-terminal
> paths and pair with `outcome IS NULL` and `completed=False`.
>
> That last distinction is what this promise turns on. `buffered` means the row
> has not decided yet and still may; `abandoned` (ADR-038, accepted 6 August
> 2026 and shipped in 0.8.0) means the row never decided and never will,
> because its run terminated in a state no resume can recover. An abandoned row
> is still a recorded outcome, written by run finalization — so the promise
> above holds, and a reader can tell an abandoned row from a still-buffered one
> rather than finding silence at both.

**Not yet met in 0.8.22:** When a source discards a rejected row, the validation record gives the reason and the destination `discard`. That row has no token outcome.

### 1.3 Hash Integrity

**Promise:** Hashes are stable and verifiable.

- Same data → same hash (deterministic)
- Hash algorithm versioned (`sha256-rfc8785-v2`)
- NaN/Infinity strictly rejected (not silently converted)
- Integers beyond ±(2**53-1) strictly rejected; sources handle such rows under their validation failure policy
- Stored canonical JSON reads back to the value that was hashed (a double printed in integer notation stays a double)
- Payload store verifies hash on read

**Not yet met in 0.8.22:** Within the safe integer range, a double such as `5.0` reads back as the integer `5`.

### 1.4 Payload Retention

**Promise:** Hashes survive payload deletion.

When a stored payload is no longer there:
- Metadata remains (who, what, when)
- Hashes remain (integrity verification)
- `explain()` reports "payload no longer available"
- Audit trail integrity preserved

Row and call readers report `missing` when a referenced file is absent.
**Not yet met in 0.8.22:** `explain()` says that the content is not available, but not why.
Replay requires the original content. See [payload storage and capacity](../runbooks/database-maintenance.md#payload-retention).

---

## 2. EXECUTION GUARANTEES

### 2.1 DAG Execution Order

**Promise:** Transforms execute in topological order.

- Dependencies respected
- No transform sees data before its predecessors complete
- Parallel paths are independent (no cross-contamination)

### 2.2 Token Isolation

**Promise:** Forked tokens are independent.

When a row forks to parallel paths:
- Each branch gets its own copy of the data
- Mutations in one branch don't affect siblings
- Audit trail records each branch separately

### 2.3 Gate Routing

**Promise:** Gates route deterministically.

- Same row + same condition = same destination
- Routing reason recorded in audit trail
- Invalid destinations rejected at configuration time

### 2.4 Aggregation Triggers

**Promise:** Triggers fire as configured.

| Trigger | Behavior |
|---------|----------|
| Count | Fires when count threshold reached |
| Timeout | Fires when timeout period elapses, including while the source is idle |
| End-of-source | Always fires when source exhausted |

With several sources, "end of source" means the end of the last one.

### 2.5 Retry Semantics

**Promise:** Retries are explicit and recorded.

- Each attempt is a separate audit record
- Transient errors retry with backoff
- Permanent errors fail immediately
- Max retries respected
- Final outcome clear

---

## 3. DATA GUARANTEES

### 3.1 Source Validation

**Promise:** Invalid source data doesn't crash the pipeline.

- Malformed rows quarantined, or left out where the pipeline is set to `discard`; the validation failure is recorded in either case
- Original data preserved in quarantine
- Valid rows continue processing
- Quarantine reason recorded
- If parsing stops early, the run reports the source and reason

**Not yet met in 0.8.22:** For a CSV row with the wrong number of fields, quarantine keeps the fields but not the original quotation marks. The line `4,"only two"` is stored as `4,only two`.

### 3.2 Schema Contracts

**Promise:** Plugins declare their data requirements.

- Sources declare guaranteed output fields
- Transforms declare required input fields
- DAG construction validates compatibility
- Mismatches rejected before execution

**Not yet met in 0.8.22:** With an observed schema, some field requirements can be checked only when rows arrive.

### 3.3 Field Normalization

**Promise:** Messy headers become valid identifiers.

- Unicode normalized (NFC)
- Non-identifier characters replaced
- Collisions detected and reported
- Original→normalized mapping recorded

---

## 4. EXTERNAL CALL GUARANTEES

### 4.1 Call Recording

**Promise:** External calls are fully recorded. A missing file, a hash-only
record and a call with no recorded response have distinct states.

**Not yet met in 0.8.22.** Source adapters, repeated Dataverse writes, hidden
retries inside cloud SDKs, token exchanges and Composer guard attempts still
need individual dispatch records. Telemetry delivery is outside the pipeline
call record.

| Recorded | Details |
|----------|---------|
| Request | Full payload, hash, timestamp |
| Response | Full payload, hash, timestamp |
| Latency | Provider time in milliseconds, null when unmeasured |
| Limiter wait | Time acquiring capacity in milliseconds, null when unmeasured |
| Status | `sent` while the outcome is unknown, then `success` or `error` with the HTTP status code or error type |
| Effect | `reads`, `changes` or `paid` |
| Provider | Service identifier |
| Call type | Kind of external call |

**Not yet met in 0.8.22:** An intermediate HTTP redirect records the status and headers without the response body. A successful model call can include the provider’s reply without the HTTP status code.

### 4.2 Rate Limiting

**Promise:** Rate limits are respected (when configured).

LLM plugins include built-in rate limiting:
- Configurable requests per minute (`rate_limit.default_requests_per_minute`, with per-service overrides under `rate_limit.services`)
- Optional wait cap in seconds, with no cap by default. A refusal occurs before dispatch and follows the configured error route for transforms.
- Automatic backoff on 429 responses
- No silent failures from rate exhaustion

Web runs share one rolling allowance per service in Sessions across workers,
restarts and continuations.

**Not yet met in 0.8.22:** CLI workers count separately unless they share
the same `rate_limit.persistence_path`.

---

## 5. RECOVERY GUARANTEES

### 5.1 Checkpoint Recovery

**Promise:** Interrupted runs can resume.

**Not yet met:** A run needs recoverable input and proof for each uncertain output write to finish. [Check the target before repairing missing rows](../runbooks/sink-effect-recovery.md#finish-the-work-after-unknown).

- Checkpoints created at processing boundaries
- `elspeth resume <run_id> --execute` continues from the last checkpoint and processes the rows that are not finished
- A web server continues the running runs that a web server started;
  `elspeth resume` takes such a run only after it has ended
- Already-processed rows not reprocessed
- Aggregation state restored

**Not yet met in 0.8.22.** If the web server freezes or its host sleeps,
the session lease expires 30 seconds after its last renewal by default.
If a source is still loading, recovery can then end the run.

The web service ends a run that was handed over repeatedly without making progress.

### 5.2 Idempotent Sinks

**Promise:** Sinks can be safely re-run.

- Idempotency keys provided to sinks
- Same key = same operation (for idempotent sinks)
- Non-idempotent sinks explicitly flagged
- Recovery checks the recorded write against its target. It never repeats an uncertain write on a guess. Independent outputs continue, and row-by-row outputs continue checking and writing the other rows. A file or batch written in one operation stays together. Later writes to the same output wait, including rows sent there by another output. A resume checks unresolved writes again and keeps confirmed writes.

**Not yet met:** A new run of the same pipeline is a new operation and writes its output again. A separate repair run must include only rows verified missing from its target.

---

## 6. CONFIGURATION GUARANTEES

### 6.1 Validation Before Execution

**Promise:** Invalid configurations fail fast.

`elspeth validate` catches:
- Invalid plugin references
- Invalid sink references in routes
- Schema incompatibilities
- Missing required fields

**Not yet met in 0.8.22:** `elspeth validate` can check only the fields known before the run. Some mismatches with observed fields first appear during execution.

### 6.2 Environment Variables

**Promise:** `${VAR}` syntax works.

- Variables expanded at load time
- Missing required variables fail with clear message
- Default values supported: `${VAR:-default}`

### 6.3 No Implicit Behavior

**Promise:** Explicit over implicit.

- `--execute` required to actually run
- Dry-run is the safe default
- No silent data modification

**Not yet met in 0.8.22:** `elspeth join` starts a worker on a running pipeline without an `--execute` flag or a dry run.

---

## 7. WHAT ELSPETH DOES NOT GUARANTEE

### 7.1 Performance — AMENDED in RC-6

ELSPETH prioritizes correctness and auditability over throughput. It is not designed for:
- High-throughput streaming (use Kafka/Flink)
- Sub-millisecond latency (audit recording has overhead)
- Concurrent processing (single-threaded in RC-3)

> **§7.1 amendment (RC-6, 10 June 2026):** "Single-threaded in RC-3" remains accurate as a description of the RC-3 engine. As of RC-6 the engine processes rows through a durable, lease-based token work queue: token lifecycles overlap — a later row's token can advance while an earlier row's token is durably parked at an aggregation barrier or awaiting a sink write — but each worker computes one token at a time. As of 0.6.0 a run may be processed by a single leader plus claim-only follower workers joined via `elspeth join <run_id>` (ADR-030), coordinated through lease/CAS-guarded durable work state on a shared WAL-mode landscape database on one host. Within a worker, a model step can run several queries for one row in parallel. Cross-source ingest is sequential in configuration declaration order by design. The non-guarantee stands: ELSPETH still does not promise concurrent processing as a performance property. What the scheduler does guarantee — deterministic ordering, durable work state, and crash recovery — is documented in §15.

### 7.2 Access Control — AMENDED in RC-5

> **§7.2 amendment (RC-5.2, 19 May 2026):** The original RC-3 wording of this section ("ELSPETH is not multi-user") is no longer true. Multi-user session support landed in RC-5 with three authentication providers. The guarantees for the new surfaces are documented in §11 (Authentication and identity) and §13 (Multi-user session) below.

What ELSPETH **does not** guarantee at the policy level:

- **Organisational policy enforcement.** The platform enforces the access rules you configure. It does not decide *which* identities are valid, *which* groups have which roles, or *which* data classifications are permitted in which sinks — those decisions belong to the deploying organisation's policy.
- **Network-level isolation.** If ELSPETH is exposed on a network, the deployer remains responsible for network-level controls (TLS termination, firewall rules, reverse proxy authentication) in addition to ELSPETH's application-level authentication.
- **Data redaction profiles.** Output redaction at the sink boundary is on the roadmap but is not contractually guaranteed in RC-5.2.

### 7.3 External System Behavior

ELSPETH records what external systems return, but cannot guarantee:
- LLM response quality or consistency
- External API availability
- Third-party rate limit behavior

### 7.4 True Idle Timeouts

Aggregation timeout triggers are polled while source iteration waits, so buffered
aggregation batches can flush during complete source idle periods without
requiring heartbeat rows. The same idle-polling pass checks coalesce timeouts,
and a configured coalesce timeout alone enables source-idle polling. A
coalesce-only streaming pipeline can therefore resolve pending groups while
waiting for the next source row without heartbeat rows or source completion.
These checks run while source iteration is waiting rather than as an always-on
background timer.

---

## 8. BREAKING THE CONTRACT

If ELSPETH fails to uphold these guarantees, that's a bug. Report it.

**Contract violations are P0 bugs.** They block release.

Examples of contract violations:
- Row entered system but no outcome recorded
- Hash changed for same input data
- Explain returned incomplete lineage
- Fork tokens shared mutable state
- Checkpoint resume reprocessed completed rows

---

## 9. VERSIONING

This contract is versioned with the software.

| Version | Date | Changes |
|---------|------|---------|
| 0.8.0 (§1.2, §11, §13 amendments) | September 2026 | §1.2 amended — the RC-3 outcome vocabulary is superseded by the ADR-019 two-axis terminal model (three `TerminalOutcome` values, sixteen `TerminalPath` values); ADR-038 adds the non-terminal `abandoned` path in this release. §11 amended — five authentication providers, not three; the bearer access-token path is deleted in favour of ID-token verification against the discovered issuer and JWKS; identity administration is gated on an active deployment-wide `admin` role and token issuance on an `active` access state. §13.1 amended — the principal identifier is an `identities.identity_id` and the no-local-users-table justification for declaring no foreign key is retired. §10 and §4.2 corrected to the shipped interfaces. |
| 0.7.1 (§16 addition) | July 2026 | AWS ECS operator telemetry keeps Landscape authoritative, fixes web OTLP routing to the task-local collector, restricts dimensions, and makes collector loss observable but best effort. |
| RC-6 (§15 addition) | June 2026 | §15 Multi-source execution and token scheduling guarantees. §7.1 amended — "single-threaded in RC-3" scoped to RC-3 history; current concurrency posture (single leader plus claim-only follower workers per ADR-030, overlapping token lifecycles, sequential cross-source ingest) stated explicitly. |
| RC-5.2 (§11–§14 additions) | May 2026 | §11 Authentication and identity guarantees; §12 Secret-reference handling; §13 Multi-user session; §14 Composer authoring. §7.2 amended — "ELSPETH is not multi-user" disclaimer no longer accurate; replaced with organisational-policy boundary statement. |
| RC-3 | Feb 2026 | Declarative DAG wiring, graceful shutdown, DROP-mode handling, gate plugin removal, telemetry hardening, test suite v2 migration |
| RC-2 | Feb 2026 | Initial contract, bug fixes, checkpoint compatibility |

Future versions may:
- Add new guarantees (backward compatible)
- Deprecate guarantees with migration path
- Never silently remove guarantees

---

## 10. THE ATTRIBUTABILITY TEST

The ultimate test of ELSPETH's contract:

```python
from elspeth.contracts.enums import TerminalOutcome, TerminalPath
from elspeth.core.landscape import explain
from elspeth.core.landscape.factory import RecorderFactory

def test_attributability(factory: RecorderFactory, run_id: str, token_id: str):
    """Given any output, prove complete lineage to source."""
    lineage = explain(factory.query, factory.data_flow, run_id, token_id=token_id)
    assert lineage is not None

    # Source exists
    assert lineage.source_row is not None
    assert lineage.source_row.source_data_hash is not None

    # Processing recorded
    assert len(lineage.node_states) > 0
    for state in lineage.node_states:
        assert state.input_hash is not None
        if state.status == "completed":
            assert state.output_hash is not None

    # Terminal state recorded, on both axes of the ADR-019 terminal model
    assert lineage.outcome is not None
    if lineage.outcome.completed:
        assert lineage.outcome.outcome in (
            TerminalOutcome.SUCCESS,
            TerminalOutcome.FAILURE,
            TerminalOutcome.TRANSIENT,
        )
    else:
        # The two non-terminal paths pair with a NULL outcome.
        assert lineage.outcome.outcome is None
        assert lineage.outcome.path in (TerminalPath.BUFFERED, TerminalPath.ABANDONED)

    # Call linkage valid
    for call in lineage.calls:
        assert any(s.state_id == call.state_id for s in lineage.node_states)
```

If this test fails for any output that ELSPETH produced, the contract is broken.

---

## 11. AUTHENTICATION AND IDENTITY (RC-5.2)

> **§11 amendment (0.8.0, 7 September 2026):** the RC-5.2 statements below
> remain accurate as a description of the RC-5.2 identity surface. Three things
> changed in 0.8.0 and govern instead.
>
> **§11.1 — five providers, not three.** `local`, `oidc`, `entra`, `vanguard`
> and `google` (`src/elspeth/contracts/auth.py:14`). Vanguard uses the
> configured issuer. Google uses a fixed issuer.
>
> **§11.1 — the bearer access-token path is deleted.** The legacy browser path
> that consumed an IdP access token as a credential was removed in the identity
> sprint. ELSPETH now verifies the **ID token** against the discovered issuer
> and JWKS. Only Vanguard uses the access token, once, to call userinfo.
> ELSPETH never validates it as a credential or stores it. The `token_use=access`
> binding and the Entra optional group-claim assertion described below no
> longer exist — `IdTokenClaims` carries a closed field set and deliberately
> does not read IdP group or role claims
> (`src/elspeth/web/auth/claims.py:65-107`).
>
> **§11.4 — role checks in 0.8.22.** Token issuance requires an active
> identity (`src/elspeth/web/auth/sso.py:1298`): `pending` and `disabled` are
> refused, and an unrecognised state is a refusal rather than a pass. Identity
> administration requires a live deployment-wide `admin` grant, checked against
> the store per request and again inside every mutation's transaction, with one
> delegated action:
> an approver can appoint a curator for a direct report under workflow
> governance (`src/elspeth/web/auth/identity_admin_routes.py:667-706`).
> The `user`, `approver`, `reviewer` and `curator` roles govern pipeline
> work, approvals, attestations and library curation respectively.
> `auditor` and `oversight` remain reserved (`src/elspeth/contracts/auth.py:39-55`).

### 11.1 Provider Coverage

**Promise:** Five authentication providers are supported, each with its declared validation surface.

| Provider | Use case | Validation surface |
|----------|----------|--------------------|
| Local username/password | Development; air-gapped deployments | Per-deployment user database; bcrypt-hashed credentials |
| OpenID Connect | Federated identity against a generic OIDC IdP or Cognito user pool | Exact issuer and JWKS verification; ID-token signature and required `exp`/`iat`/`iss`/`sub`/`aud` envelope; authorization-code S256 PKCE and single-use state callback |
| Microsoft Entra ID | Enterprise federation against Azure AD / Entra | All OIDC checks plus tenant ID validation |
| Vanguard | Federated identity against a Vanguard IdP profile | OIDC checks plus a userinfo subject that matches the ID token |
| Google | Federated identity against Google Workspace | OIDC checks plus a verified email and a matching hosted domain |

The closed discriminator is `AuthProviderType` (`src/elspeth/contracts/auth.py:14`).
Per the §11 amendment above, the bearer access-token path and the Entra
optional group-claim assertion no longer exist.

### 11.2 Principal Recording

**Promise:** Every authenticated action records the principal that performed it.

- Session creation records the authenticated principal in the audit trail
- Pipeline configuration changes record the authoring principal
- Pipeline-execution attempts record the requesting principal
- Preference mutations record the mutating principal

**Not yet met in 0.8.22:** The operational log names the administrator who creates a local account, resets a password or deletes an account. When deletion retires a linked identity, the identity audit record names the actor as `operator`.

**Not yet met in 0.8.22:** The session access log records who opens the audit view of a conversation. It does not record owners opening their own conversation.

### 11.3 Authentication Failure Is Recorded

**Promise:** Failed authentication attempts produce an audit record, not a silent rejection.

- The audit trail distinguishes "principal not recognised" from "principal recognised but credentials rejected"
- Repeated failures against the same principal are recorded in sequence

**Not yet met in 0.8.22:** For local sign-in, the record uses one failure category for an unknown user name and a wrong password.

**Not yet met in 0.8.22:** Above the authentication rate limit, attempts are not recorded one by one. [Security assurance 08, section 1.3](../security-assurance/08-logging-audit-and-monitoring.md#13-authentication-and-administrative-events) describes what is counted.

### 11.4 Authentication Is Not Authorisation

**Boundary clarification.** ELSPETH authenticates principals. It does not enforce organisational authorisation policy. The deploying organisation is responsible for deciding which principals may perform which actions; ELSPETH's audit trail provides the evidence on which such policy can be enforced and reviewed.

---

## 12. SECRET-REFERENCE HANDLING (RC-5.2)

### 12.1 Secret Values Never Appear in Configuration

**Promise:** Credentials are referenced by name in pipeline configuration; the value is resolved at run time.

- Configuration files contain `${VAULT_NAME}` references, not literal secret values
- A pipeline configuration containing a literal credential is a contract violation (P0 bug)
- Audit trail records the *reference*, never the *value*

### 12.2 Resolution Is Audited

**Promise:** Every secret resolution writes a record to the `secret_resolutions` audit table.

**Not yet met in 0.8.22:** A check whether a stored name is available creates no record.

**Not yet met in 0.8.22:** An access without a writable Landscape is recorded
in the structured operational log rather than the `secret_resolutions` table.

**Not yet met in 0.8.22:** A command-line process that is killed after it reads
a secret and before it opens its Landscape leaves no `secret_resolutions` row.

**Not yet met in 0.8.22:** Web process bootstrap does not record its access to
the Web signing key.

**Not yet met in 0.8.22:** Web process bootstrap does not record its access to
SSO credentials.

**Not yet met in 0.8.22:** Web process bootstrap does not record its access to
the Sessions database URL.

**Not yet met in 0.8.22:** Web process bootstrap does not record its access to
the Landscape passphrase.

**Not yet met in 0.8.22:** Web process bootstrap does not record its access to
Composer provider credentials.

**Not yet met in 0.8.22:** Fingerprint-key reads used to fingerprint individual
values do not each create a secret-access record.

**Not yet met in 0.8.22:** Health checks do not record their `DATABASE_URL`
access.

**Not yet met in 0.8.22:** MCP database-address reads do not create a
Landscape row.

**Not yet met in 0.8.22:** The Composer user command's Landscape passphrase
access is not recorded here.

**Not yet met in 0.8.22:** Deployment doctor secret accesses are not recorded
here.

| Recorded | Detail |
|----------|--------|
| Source | `env`, `keyvault` or `user`; Key Vault rows also carry the vault URL and provider secret name |
| Trusted reference | The ELSPETH declaration used to look up the secret; Web rows also identify the requesting principal |
| Occurrence and run | The command, request, server or worker occurrence; the run when one exists |
| Begin and outcome | Web commits the begin before access; each row is then pending, successful, or settled with one closed failure class. Command-line processes commit completed accesses together |
| HMAC fingerprint | Optional keyed hash on success (NOT the value itself) |
| Timing | Begin, settlement and resolution latency |

The source is empty while a web lookup is pending or when it failed.

An access without a writable Landscape produces one structured log record
with the trusted secret name, occurrence kind and outcome. A command-line
Key Vault access also produces a pending begin marker before its provider call.
Neither includes a value, value length or provider error text. Repeating a prepared Web start
retains the first records; each server and worker access remains distinct. A
pending row has no success or failure meaning. Credentials that a provider SDK
obtains through its own default credential chain are not resolved by ELSPETH.

When present, the HMAC fingerprint allows an auditor to compare successful
resolutions under the same fingerprint key without recording or transmitting
the value itself.
Every successful Key Vault Landscape row carries that fingerprint; ELSPETH
checks the fingerprint key before asking Key Vault for the value.

### 12.3 Failed Resolution Fails the Run

**Promise:** A secret that cannot be resolved is a fatal error, not a silent default.

- Missing secret → run fails with clear error pointing at the unresolved reference
- Vault-access failure → run fails; audit record captures the vault-source and failure mode
- The run does not proceed with a fallback or empty value

**Not yet met in 0.8.22:** The command-line record can show an unsuccessful environment lookup even when a configured default supplies the value.

---

## 13. MULTI-USER SESSION (RC-5.2)

### 13.1 Session Isolation

**Promise:** Sessions are isolated by authenticated principal.

- A session created by principal A is not visible to principal B
- Preference state is keyed on the principal ID
- `sessions.user_id` is required, indexed and linked by a foreign key to `identities.identity_id`. Session records such as chat messages refer to their session.

### 13.2 Session State Is Persisted

**Promise:** In-progress authoring work survives a process restart.

- Composer turn state is committed to the session database before the response is acknowledged
- A process crash mid-turn does not lose the prior conversation history
- The next session for the same principal can resume the work-in-progress

### 13.3 Session Mutation Is Audited

**Promise:** Every mutation to session state records the principal and the operation.

This is the audit-primacy rule from §7 applied to the session subsystem: a mutation that fails its audit write fails the operation.

**Not yet met in 0.8.22:** Renaming a session does not record who renamed it or the earlier title.

---

## 14. COMPOSER AUTHORING (RC-5.2)

### 14.1 Pipeline Generation Does Not Relax Audit

**Promise:** A pipeline generated by the composer is executed by the same engine and recorded by the same audit trail as a hand-written pipeline.

- The composer is a configuration generator; the engine is unchanged
- Generated pipelines pass through the same validation as hand-written pipelines
- No "auto-generated" code path bypasses any guarantee in §1–§13

### 14.2 Composer Transcript Is Preserved

**Promise:** The full chat transcript that produced a pipeline is preserved in the session database.

- An auditor reviewing a generated pipeline can read the conversation that produced it
- Tool-call results are recorded with their inputs and outputs
- Sensitive tool-call payloads are redacted per the redaction MANIFEST; the redaction is itself recorded so the auditor knows that redaction occurred and what category

**Not yet met in 0.8.22:** Only the session owner can read the conversation here. The `auditor` role is reserved and not yet in use.

### 14.3 Composer Failures Do Not Silently Modify Pipelines

**Promise:** A composer operation that fails leaves the pipeline state unchanged.

- A failed validation does not partially apply
- A failed save reports the failure and preserves the prior committed state
- Recovery from a failed save is operator-driven, not silent

---

## 15. MULTI-SOURCE EXECUTION AND TOKEN SCHEDULING (RC-6)

### 15.1 Multiple Sources Per Run

**Promise:** A run may declare one or more named sources, and every row is durably attributed to the source it entered from.

- Each declared source is a distinct node in the execution graph
- Every row records its source node (`source_node_id`), its position within its own source (`source_row_index`, restarting at 0 per source), and its global admission position across all sources (`ingest_sequence`)
- Both identities are enforced at the schema level: `(run_id, source_node_id, source_row_index)` and `(run_id, ingest_sequence)` are unique
- Per-source identity is source-authored, never fabricated: a source that fails to supply a row index is a fatal error, not a defaulted value

### 15.2 Sequential Cross-Source Ingest

**Promise:** Sources are iterated one at a time, in configuration declaration order.

- With the same source emissions in the same order, declaration order fixes the global ingest order
- A later source's rows are not admitted until the previous source is exhausted
  **Not yet met in 0.8.22:** when a source is cut short, the next source still starts.
- This is a deliberate design property, not a limitation pending removal; concurrent source iteration would require a new architecture decision (ADR-025, ADR-026)

### 15.3 Per-Source Schema Contracts

**Promise:** Each source's rows validate under that source's own schema contract.

- Contracts do not bleed between sources: two sources with different schemas each validate independently
- The contract each source ran under is persisted per source in the `run_sources` audit table, with its hash

### 15.4 Deterministic Work Claiming

**Promise:** The token scheduler claims ready work in a fully deterministic order.

- Claim order is `ingest_sequence`, then `step_index`, then `creation_seq`. The last key records insertion order, so no two work items ever tie. A retry keeps its place.
- The same run state always yields the same claim order, regardless of how work was enqueued

**Not yet met in 0.8.22** with several workers: At the same ingest position and step, work from different parents takes its place in the order workers finish those parents.

### 15.5 Durable Token Work Queue and Crash Recovery

**Promise:** Every scheduled token continuation is recorded durably before it is processed, and crash recovery neither loses nor duplicates work.

- Work items are identified deterministically (a hash of run, token, node, and attempt), so a crash mid-enqueue is recoverable without duplicate rows
- Leases are compare-and-swap guarded: two workers cannot silently write conflicting outcomes — the loser of a race fails loudly
- An expired lease is recovered under a fresh attempt identity, preserving the prior attempt's audit records; work whose transform side is already durable (awaiting only a sink write) is recovered in place without re-executing the transform
- Scheduler state transitions are journaled in the `scheduler_events` audit table, so lease claims, expiries, and recoveries are reconstructable facts, not inferences

### 15.6 What §15 Does Not Promise

- **No compute parallelism within a worker.** Token lifecycles overlap (a token can be durably parked while later tokens advance), but each worker computes one token at a time. §7.1's performance non-guarantee stands.
- **No unbounded or distributed parallelism.** 0.6.0 supports one leader plus claim-only follower workers against the same run, joined via `elspeth join <run_id>` and coordinated by lease/CAS-guarded durable work state on a shared WAL-mode landscape database on a single host (ADR-030). ELSPETH does not promise multi-host distribution, shared-memory threading, or that adding workers yields proportional speedup.

  > **Not yet met in 0.8.22.** A second worker can change which rows go into a
  > group, their order, or which branches reach a merge first. `elspeth join`
  > refuses runs with a count trigger (including a condition that reads
  > `batch_count`), an aggregation or collector fed by a split, one aggregation
  > feeding another, or a merge that can finish without all branches.
  > It also refuses runs where a split, a fork or a step after a split,
  > fork or group sends ordinary rows to a local CSV output with an
  > observed or flexible schema, even in append mode.
  > To use several workers, declare all the output fields in a fixed schema.
  > See [which runs can take another
  > worker](../guides/user-manual.md#adding-a-worker). Let the running worker finish
  > alone. If it has stopped, use `elspeth resume <run_id> --settings <settings_file>` to check how to continue.
- **No cross-source joining at ingest.** Queue fan-in nodes coordinate scheduling only; they do not merge row data or join source schemas.

---

## 16. AWS ECS OPERATOR TELEMETRY (0.7.1)

### 16.1 Audit authority is unchanged

**Promise:** Landscape remains the permanent, authoritative record of every
pipeline run. ELSPETH records the auditable event before attempting its
operational telemetry counterpart. A CloudWatch or X-Ray receipt is never
evidence of lineage, replayability, a business decision, or a successful
Landscape write.

### 16.2 AWS telemetry routing is operator-owned

**Promise:** In AWS ECS web mode, uploaded pipeline telemetry routing is
replaced by one enabled generic OTLP exporter to the fixed task-local receiver.
Headers are empty, delivery is best effort, and only lifecycle or rows
granularity is accepted. The CloudWatch Agent sidecar—not ELSPETH—uses the ECS
task role/default credential chain to deliver metrics and traces.

The authenticated Prometheus endpoint remains available. CloudWatch metric
dimensions are restricted to bounded operator-controlled release, ECS
cluster/service, task-definition family/revision, and closed
operational enums; user, session, run, row, token, content, URL, exception,
request, account, and task identities are excluded.

The Prometheus endpoint is available once the operator has configured its access token.

### 16.3 Telemetry loss cannot rewrite audited work

**Promise:** A collector outage may degrade dashboards and alarms, but it does
not fail or roll back business processing whose Landscape writes succeeded.
Exporter failures, drops, stale delivery, and collector unavailability are
observable as bounded aggregate health. ELSPETH does not guarantee that the
best-effort CloudWatch/X-Ray copy is complete; investigations return to
Landscape for authoritative facts.

## Closing

*This is what ELSPETH promises. Nothing more, nothing less.*
