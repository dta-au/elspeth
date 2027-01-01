---
name: logging-telemetry-policy
description: >
  Full logging and telemetry policy — audit primacy, permitted/forbidden logger uses,
  superset rule, telemetry-only exemptions, and the primacy test. Use when adding or
  modifying logging statements, telemetry emission, or structlog/logger calls.
---

# Logging and Telemetry Policy

## Telemetry (Operational Visibility)

Telemetry provides **real-time operational visibility** alongside the Landscape audit trail.

- **Landscape**: Legal record, complete lineage, persisted forever, source of truth
- **Telemetry**: Operational visibility, real-time streaming, ephemeral, for dashboards/alerting. Delivery is not guaranteed

**Nothing that must be audited or kept may go only to telemetry.** An event can be lost at any time, and that is no fault.

**No Silent Failures:** Any telemetry emission point MUST either send what it has OR explicitly acknowledge "I have nothing" (with failure reason if applicable). Never silently swallow events or exceptions. This applies to `telemetry_emit` callbacks, `TelemetryManager.emit()`, exporter failures, and disabled states (log once at startup).

**Correlation:** Telemetry events include `run_id` and, where applicable, `token_id`. Use these to cross-reference with `elspeth explain` or the Landscape MCP server.

Full configuration guide (exporters, granularity levels, backpressure): `docs/guides/telemetry.md`.

## Logging Policy

**The Landscape audit system is a must-fire system with absolute primacy.** At every emission point, audit writes first — synchronously, transactionally, crash-on-failure. Only after audit succeeds does telemetry fire (async, best-effort). This ordering is non-negotiable. Logging (`logger`/`structlog`) is the channel of last resort, not a parallel record of pipeline activity.

**Permitted uses of `logger`/`structlog`:**

| Use Case | Example | Why Logging |
|----------|---------|-------------|
| **Transitory debugging** | `slog.debug("pool_state", active=3, idle=2)` | Temporary diagnostic, removed before merge or kept at DEBUG level |
| **Audit system failures** | `logger.error("Landscape write failed", exc_info=True)` | The audit system itself is broken — can't record to it |
| **Telemetry system failures** | `logger.error("Exporter crashed", exc_info=True)` | Both observability systems are down — logging is the last resort |

**Forbidden uses:**

| Anti-Pattern | Why Wrong | Correct Alternative |
|-------------|-----------|-------------------|
| Logging row-level decisions | Duplicates `node_states.success_reason_json` | Enrich `success_reason` metadata |
| Logging transform outcomes | Duplicates `node_states` status + context | Already in Landscape |
| Logging call results | Duplicates `calls` table | Already recorded by `record_call()` |
| Logging for alerting on data patterns | Logs are ephemeral, Landscape is queryable | Query `context_after_json` via MCP |
| Logging infrastructure lifecycle | Startup/shutdown/config events belong in telemetry | Emit via `_emit_telemetry()` — telemetry exporters route to dashboards |

## The Superset Rule

**The quick test:**

- Does it tell us about the semantics, status or content of a pipeline's internals? Then it is **audit**.
- Does it tell us about the status or state of ELSPETH as a system? Then it is **telemetry**. Memory pressure, for example, has no place in the audit trail.

Everything that goes to telemetry should also go to audit, unless it lacks probative value — meaning an auditor subpoenaed to explain a past run's outcomes would never reference it. The key determinant is evidential value, not volume. A high-frequency event that carries probative value (e.g., per-row gate decisions) must be audited regardless of volume. A low-frequency event that lacks probative value (e.g., "cache evicted 3 keys") should not be audited regardless of how easy it would be to include.

**Telemetry-only exemptions** (no audit required):

| Category | Example | Why no probative value |
|----------|---------|----------------------|
| **Operational metrics** | Checkpoint size, cache eviction counts, throughput counters | Describe system pressure, not data outcomes — no auditor asks "what was the checkpoint size when row 42 was processed?" |
| **System health** | Exporter failure counts, journal drop rates | Meta-operational — about the observability infrastructure itself, not the data flowing through the pipeline |

**Must audit** (even if also telemetered):

| Category | Example | Why probative |
|----------|---------|--------------|
| **Pipeline decisions** | Row processed, gate routed, transform applied, call made | Directly explains what happened to each row |
| **Run lifecycle** | Run started/finished, phase transitions | Establishes timeline and system state for the run |
| **Stored payloads** | `payload_missing`, `payload_damaged` | Recorded in `run_coordination_events` once per run, file and kind |
| **Infrastructure lifecycle** | Plugin initialised, config loaded, provider connected, model selected | Establishes what the system state was when decisions were made — "which model was active?" is a valid audit question |

## Operating Without the Audit Record

Design aim for 1.0.0: routine operation does not need access to the audit record. Design for that now:

- An operator must be able to see that a run is healthy, stuck or failed, and what to do next, from telemetry and the operator commands alone.
- Telemetry and logs carry identifiers, status and counts. They do not carry row content, prompts or replies to people who may not read the audit record.
- A runbook for operators does not start with a query on the audit database.

A status can go to both channels. The audit trail is the record, and telemetry is how the operator sees it.

## The Primacy Test

Audit always fires first, synchronously. Telemetry fires second, asynchronously. Logs fire only when the other two can't.

| Question | Channel |
|----------|---------|
| Does this have probative value for explaining a past run's outcomes? | **Audit + Telemetry** — audit first (permanent record), then telemetry (real-time view) |
| Is this useful for operational visibility but not for explaining outcomes? | **Telemetry only** |
| Is the audit or telemetry system itself broken? | **Logging** (last resort) |
