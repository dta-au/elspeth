# Telemetry Guide

ELSPETH's telemetry system provides operational visibility into pipeline execution. It streams events to external observability platforms (Datadog, Azure Monitor, Jaeger, etc.) for real-time monitoring and alerting.

## Overview

### What Telemetry Provides

- **Real-time dashboards**: Watch pipeline progress as it happens
- **Alerting**: Get notified when pipelines fail or slow down
- **Performance metrics**: Identify slow transforms and bottlenecks
- **LLM usage tracking**: Monitor token usage and latency across providers

### Relationship to Landscape Audit Trail

| Aspect | Landscape | Telemetry |
|--------|-----------|-----------|
| **Purpose** | Audit record, complete lineage | Operational visibility |
| **Persistence** | Forever (audit requirement) | Ephemeral (observability retention) |
| **Completeness** | 100% - every operation recorded | Not guaranteed. Events can be lost |
| **Source of truth** | Yes - for investigations | No - for monitoring |
| **Query interface** | SQL / MCP / `explain` CLI | External platform (Datadog, Grafana, etc.) |

**Key principle:** Landscape is the authoritative audit record. Telemetry shows how a run is going and carries no guarantee of delivery. Anything that must be kept or proven belongs in Landscape and never only in telemetry. Use telemetry to investigate issues and verify the findings against Landscape.

### When to Use Which

Facts about the meaning, status or content of a pipeline belong in the audit trail. Facts about the state of ELSPETH as a system, such as memory pressure, belong in telemetry.

| Scenario | Use Landscape | Use Telemetry |
|----------|---------------|---------------|
| "Why did row 42 get routed to quarantine?" | Yes | No |
| "Are any pipelines currently failing?" | No | Yes |
| "What was the average LLM latency today?" | No | Yes |
| "Show complete lineage for this output" | Yes | No |
| "Alert me when error rate exceeds 5%" | No | Yes |
| "Reproduce the exact input to this LLM call" | If the request body was stored and is available | No |

## Configuration

### Enabling Telemetry

Add a `telemetry` section to your pipeline settings:

```yaml
telemetry:
  enabled: true
  granularity: rows
  exporters:
    - name: console
      options:
        format: pretty
```

### Granularity Levels

Granularity controls which events are emitted:

| Level | Events Emitted | Typical Volume | Use Case |
|-------|----------------|----------------|----------|
| `lifecycle` | `RunStarted`, `RunFinished`, `PhaseChanged`, `ResourceCleanupFailed`, `DataverseLoadStatistics`, `RAGRetrievalStatistics`, `EngineSpanCompleted` (`run` and `source` spans) | ~10-20 per run | Production (minimal overhead) |
| `rows` | Above + `RowCreated`, `TransformCompleted`, `GateEvaluated`, `TokenCompleted`, `FieldResolutionApplied`, `EngineSpanCompleted` (`row`, `transform`, `gate`, `aggregation`, `sink` spans) | N x M (rows x transforms) | Production (standard) |
| `full` | Above + `ExternalCallCompleted`, which can include LLM prompts, replies and HTTP bodies | High | Debugging, development |

**Before enabling `full`**, get approval for each destination to receive the data in those calls, including personal information. Console JSON, Azure Monitor and Datadog can include the content. The OTLP exporter omits request and response payloads.

**Performance guidance:**
- `lifecycle`: < 1% overhead
- `rows`: < 5% overhead
- `full`: < 10% overhead (LLM-heavy pipelines may vary)

### Backpressure Modes

When exporters can't keep up with event volume:

| Mode | Behavior | Trade-off |
|------|----------|-----------|
| `block` | Wait up to 30 seconds for queue space | May slow the pipeline and drop an event on timeout |
| `drop` | Drop oldest events when buffer full | Fast pipeline, may lose events |

```yaml
telemetry:
  backpressure_mode: drop  # The default is block
```

**Recommendation:** Use `drop` in production, so that a run does not wait for monitoring. Use `block` while debugging, to lose fewer events. Neither mode guarantees delivery.

### Failure Handling

```yaml
telemetry:
  # If true, report repeated total failure as an error on flush
  # If false, log CRITICAL and continue without telemetry
  fail_on_total_exporter_failure: true  # Default
  max_consecutive_failures: 10           # Default
```

Telemetry uses aggregate logging to avoid "Warning Fatigue" - it logs every 100 dropped events, not every single one.

## Exporters

### Console Exporter

Writes events to stdout/stderr for testing and local debugging.

When a CLI command uses `--format json` or `--json`, stdout carries only the
command's JSON output. Console telemetry goes to stderr in that mode, even
with `output: stdout`. This applies to both pretty and JSON telemetry.

```yaml
telemetry:
  enabled: true
  exporters:
    - name: console
      options:
        format: json    # json (default) | pretty
        output: stdout  # stdout (default) | stderr
```

**Example output (pretty format):**
```
[2026-01-30T10:15:30.123456] RunStarted: run-abc123 (config_hash=def456, rate_limit_policy=RateLimitSummary(enabled=True, default_requests_per_minute=200, default_limiter_wait_seconds=None, service_count=0, services=(), truncated=False), source_plugin=csv)
[2026-01-30T10:15:30.234567] RowCreated: run-abc123 (row_id=row-001, token_id=tok-001)
```

**Example output (json format):**
```json
{"event_type": "RunStarted", "timestamp": "2026-01-30T10:15:30.123456", "run_id": "run-abc123", "config_hash": "def456", "source_plugin": "csv", "rate_limit_policy": {"enabled": true, "default_requests_per_minute": 200, "default_limiter_wait_seconds": null, "service_count": 0, "services": [], "truncated": false}}
```

### OTLP Exporter

Exports to any OpenTelemetry Protocol compatible backend (Jaeger, Tempo, Honeycomb, Grafana Cloud, etc.).

```yaml
telemetry:
  enabled: true
  exporters:
    - name: otlp
      options:
        endpoint: ${OTEL_ENDPOINT}  # e.g., "http://localhost:4317"
        headers:
          authorization: "Bearer ${OTEL_TOKEN}"
        batch_size: 100  # Events per batch (default: 100)
        service_name: elspeth
        service_version: "0.8.22"  # optional
        deployment_environment: production  # optional
        cloud_provider: aws  # optional, explicit; the generic exporter is vendor-neutral
```

Use unique gRPC text metadata names containing ASCII letters, digits, dots,
underscores or hyphens. ELSPETH lowercases names and rejects duplicates after
conversion. Names ending in `-bin` require binary metadata and are unsupported.
Use printable ASCII strings for values, with spaces only inside the string.
If `headers` is omitted, null or empty, the OpenTelemetry SDK checks
`OTEL_EXPORTER_OTLP_TRACES_HEADERS` first, then `OTEL_EXPORTER_OTLP_HEADERS`.

**Required dependency:**
```bash
uv sync --frozen
```

The OTLP exporter is a locked base dependency; no ad-hoc package install is
required.

**Span mapping:**
- `span.name` = Event class name (e.g., "TransformCompleted"). For
  `EngineSpanCompleted` it is the engine span name instead (`run`, `source`,
  `row`, `transform`, `gate`, `aggregation`, `sink`), and the class name is
  carried as the `event_type` attribute.
- `span.trace_id` = Derived from `run_id` (consistent within run)
- `span.attributes` = A bounded allowlist of non-content event fields. Request/
  response payloads, provider endpoints, exception text, credentials, URLs,
  local paths, and raw AWS identifiers are never exported.
- `span.start_time` = Event timestamp (instant spans - events are points in
  time). `EngineSpanCompleted` is the exception: the span runs from
  `started_at` to the completion timestamp, so it retains its real duration,
  and it sets a parent span context from `parent_span_id`. This exporter is
  therefore one of the backend-native parent link paths.

The delivery health snapshot distinguishes attempted, delivered, failed,
dropped, and still-pending events. Buffering is not delivery. OTLP transport,
flush, and shutdown failures are operational telemetry failures and never
become evidence that a pipeline action did or did not occur.

#### AWS ECS operator profile

The AWS ECS web service uses the same vendor-neutral OTLP exporter and sends to
the task-local collector. ELSPETH does not call CloudWatch APIs, perform SigV4,
or accept AWS credentials for telemetry; the CloudWatch Agent sidecar owns
those responsibilities through the ECS task role.

```yaml
telemetry:
  enabled: true
  granularity: lifecycle
  fail_on_total_exporter_failure: false
  exporters:
    - name: otlp
      options:
        endpoint: http://127.0.0.1:4317
        headers: {}
        service_name: elspeth-web
        service_version: "git-deadbeef"
        deployment_environment: production
        cloud_provider: aws
        aws_ecs_cluster_name: elspeth-production
        aws_ecs_service_name: elspeth-web
        aws_ecs_task_family: elspeth-web-task
        aws_ecs_task_revision: "42"
        batch_size: 100
```

The web deployment contract requires these bounded identities explicitly.
`service_version` is the operator-approved release SHA or image digest for the
running deployment; the ECS values are cluster/service names and task
definition family/revision, never task/account ARNs or per-task IDs. The same
resource attributes are applied to web metrics and pipeline lifecycle spans so
dashboard filters correspond to labels that are actually delivered.

Landscape remains permanent, authoritative, and must-fire. Telemetry is
ephemeral, operational, and best-effort; a collector receipt is never audit or
lineage evidence. CLI and batch authors retain the generic endpoint/header
contract and may opt into `lifecycle`, `rows`, or `full` volume. In AWS ECS web
execution, the operator-owned overlay is mandatory, ignores uploaded telemetry
routing, and permits only `lifecycle` or `rows`; `full` can carry request and
response content and is rejected for production AWS operation.

### Azure Monitor Exporter

Exports to Azure Application Insights for native Azure observability.

```yaml
telemetry:
  enabled: true
  exporters:
    - name: azure_monitor
      options:
        connection_string: ${APPLICATIONINSIGHTS_CONNECTION_STRING}
        batch_size: 100  # Events per batch (default: 100)
        service_name: "my-pipeline"  # Service name in App Insights (required)
        service_version: "1.0.0"  # Service version (optional)
        deployment_environment: "production"  # Environment tag (optional)
```

**Required dependency:**
```bash
uv sync --frozen --extra azure
```

**Azure-specific features:**
- Spans include `cloud.provider=azure` for filtering
- Full integration with Application Insights Distributed Tracing blade
- Compatible with Azure Monitor alerting rules
- Resource attributes (`service.name`, `service.version`, `deployment.environment`) for proper service identification

**Finding your connection string:**
1. Go to Azure Portal > Application Insights resource
2. Overview > Connection String (copy)
3. Load it from the approved secret store:
   `: "${APPLICATIONINSIGHTS_CONNECTION_STRING:?load the connection string}"`

### Datadog Exporter

Exports to Datadog via the native ddtrace library for full APM integration.

```yaml
telemetry:
  enabled: true
  exporters:
    - name: datadog
      options:
        service_name: elspeth-pipeline  # Required
        env: production             # Required
        agent_host: localhost       # Required
        agent_port: 8126            # Required
        version: "1.0.0"            # Optional service version tag
```

**Required dependency:** `ddtrace` is not part of ELSPETH's maintained
lockfile or deployment extras. Use the Datadog exporter only from a separately
reviewed, locked downstream environment that adds a compatible `ddtrace`;
do not modify the repository `.venv` ad hoc.

**Datadog-specific features:**
- All event fields available as `elspeth.*` tags
- Native Datadog APM integration
- Completed engine spans retain their real duration and expose stable
  `elspeth.trace_id`, `elspeth.span_id`, and `elspeth.parent_span_id`
  correlation tags. They set `elspeth.hierarchy_mode=correlation_tags` because
  the public `ddtrace` `Tracer.start_span` API cannot accept the caller-selected
  current span ID required to reconstruct ELSPETH's post-hoc completion-event
  hierarchy. Use the OTLP or Azure Monitor exporter when backend-native parent
  links are required.
- Works with local Datadog Agent

**Using with Datadog Agent (recommended):**
```bash
# Start Datadog Agent (Docker example)
: "${DD_AGENT_IMAGE:?set an operator-approved immutable Datadog Agent image reference}"
docker run -d --name dd-agent \
  -e DD_API_KEY="${DD_API_KEY:?load the Datadog key from the secret store}" \
  -e DD_APM_ENABLED=true \
  -p 8126:8126 \
  "$DD_AGENT_IMAGE"
```

## Secrets Handling

**All secrets MUST come from environment variables, never hardcoded in config files.**

**Standard practice:** keep non-sensitive settings (endpoint, batch_size, service_name, env) in YAML; keep secrets (tokens, connection strings, API keys) in `.env` and reference them with `${VAR}`.

ELSPETH uses `${ENV_VAR}` substitution in pipeline config values:

```yaml
# settings.yaml - non-sensitive config only, secrets via env vars
telemetry:
  enabled: true
  exporters:
    - name: otlp
      options:
        endpoint: http://localhost:4317
        headers:
          authorization: "Bearer ${OTEL_TOKEN}"
```

```bash
# .env file (gitignored) - secrets for local development
OTEL_TOKEN=fake_otel_token_for_docs_only
```

| Secret Type | Environment Variable |
|-------------|---------------------|
| OTLP auth token | `OTEL_TOKEN` |
| Azure Monitor | `APPLICATIONINSIGHTS_CONNECTION_STRING` |
| Datadog Agent API key | `DD_API_KEY` (for the Datadog Agent process, not ELSPETH exporter options) |

## Correlation Workflow

### From External Alert to Landscape Explain

When an alert fires in your observability platform, follow this workflow to investigate:

1. **Extract `run_id` from the alert**

   Datadog example:
   ```
   Alert: ELSPETH pipeline failed
   Tags: elspeth.run_id:run-abc123, elspeth.event_type:RunFinished, elspeth.status:failed
   ```

2. **Get failure context with Landscape MCP**

   ```bash
   # Start MCP server
   elspeth-mcp --database sqlite:///./runs/audit.db
   ```

   Then use `get_failure_context(run_id="run-abc123")` to see:
   - Failed node states
   - Error messages
   - Failed rows

3. **Investigate specific row lineage**

   If you need to see what happened to a specific row:
   ```bash
   elspeth explain --run run-abc123 --row row-001 --database ./runs/audit.db
   ```

   Or via MCP: `explain_token(run_id="run-abc123", row_id="row-001")`

4. **Review external call details**

   For LLM failures, check `request_ref` and `response_ref` in `calls` for references to stored payloads.

### Example: Datadog Alert to Root Cause

**Scenario:** Datadog alert fires: "ELSPETH error rate > 5%"

1. **Click through to trace:**
   - Service: `elspeth-pipeline`
   - Span: `TransformCompleted`
   - Tag: `elspeth.status=failed`
   - Tag: `elspeth.run_id=run-xyz789`
   - Tag: `elspeth.node_id=llm_classifier`

2. **Query Landscape for details:**
   ```sql
   -- Via MCP query() tool
   SELECT state_id, status, error_json, input_hash, output_hash
   FROM node_states
   WHERE run_id = 'run-xyz789' AND node_id = 'llm_classifier' AND status = 'failed'
   LIMIT 10
   ```

3. **Get full error context:**
   ```
   explain_token(run_id="run-xyz789", row_id="row-042")
   ```

4. **Root cause identified:**
   - LLM returned malformed JSON
   - Transform correctly quarantined the row
   - Fix: Update prompt to be more explicit about JSON format

## Troubleshooting

### Events Not Appearing in Observability Platform

**Check telemetry is enabled:**
```yaml
telemetry:
  enabled: true  # Must be true
```

**Check granularity level:**
```yaml
telemetry:
  granularity: rows  # 'lifecycle' may not include the events you expect
```

**Check exporter configuration:**
- Verify endpoint is reachable
- Verify credentials are correct (check for typos in env var names)
- Check exporter logs for connection errors

**Enable console exporter for debugging:**
```yaml
telemetry:
  exporters:
    - name: console
      options:
        format: pretty
    - name: otlp
      options:
        endpoint: ${OTEL_ENDPOINT}
```

### Events Being Dropped

**Symptoms:**
- Log message: "Telemetry events dropped due to backpressure"
- Missing events in observability platform

**Solutions:**
1. Reduce granularity: `full` -> `rows` -> `lifecycle`
2. Check exporter endpoint latency
3. Switch to `block` backpressure mode to lose fewer events. For a complete record use Landscape

The async export queue is a fixed internal buffer and has no settings surface;
granularity and `backpressure_mode` are the only tunable levers.

### An Exporter Failed With an Error of Its Own

**Symptoms:**
- Log message: "A telemetry exporter failed with an error of its own", with the type of the error
- No more telemetry arrives from this process
- Log message at the end of the process or of the web run: "Telemetry events were lost in this process", with the
  number in `events_dropped`

This is a fault in the exporter or in its library, not a failed connection.
ELSPETH stops the export for this process, counts the events from then on as
dropped, and the run goes on and ends as it would without telemetry. A command
no longer fails for it, so watch for these messages if you rely on telemetry.
Audit records are not affected. A web server starts the export again with its
next run. `fail_on_total_exporter_failure` is about failed connections and keeps
its meaning.

### All Exporters Failing

**Symptoms:**
- Log message: "ALL telemetry exporters failing - events dropped"
- With `fail_on_total_exporter_failure: true` (default), the next flush raises an error after `max_consecutive_failures` consecutive total failures. **Not yet met in 0.8.22:** The run should then fail.
- With `fail_on_total_exporter_failure: false`, telemetry disables itself after repeated total failures

**Solutions:**
1. Check network connectivity to all exporter endpoints
2. Verify all credentials are valid
3. Check exporter service status (Datadog Agent, OTLP collector, etc.)
4. Review exporter-specific logs

### Debug Mode

For detailed telemetry debugging, set log level to DEBUG:

```python
import logging
import structlog
structlog.configure(wrapper_class=structlog.make_filtering_bound_logger(logging.DEBUG))
```

This will show:
- Exporter configuration details
- Batch export counts
- Individual event processing

## Telemetry Health Metrics

The TelemetryManager exposes health metrics:

| Metric | Description | Warning Threshold |
|--------|-------------|-------------------|
| `events_emitted` | Successfully delivered events | N/A |
| `events_dropped` | Failed to deliver to any exporter | > 0 |
| `queue_drops` | Enqueue/backpressure losses (excludes exporter delivery failures) | > 0 |
| `observer_failures` | Event-observer callbacks that raised (contained, never breaks a row) | > 0 |
| `exporter_failures` | Per-exporter failure counts | Trend increasing |
| `consecutive_total_failures` | Current streak of all-exporter failures | > 5 |

They are values inside the process. The log names `events_dropped` when events are lost, as described under
[An Exporter Failed With an Error of Its Own](#an-exporter-failed-with-an-error-of-its-own) and
[All Exporters Failing](#all-exporters-failing).

## Performance Tuning

| Scenario | Recommended Settings |
|----------|---------------------|
| Development/debugging | `granularity: full`, console exporter |
| Production (low volume) | `granularity: rows`, OTLP with batching |
| Production (high volume) | `granularity: lifecycle`, tune `backpressure_mode` |
| CI/CD pipelines | `enabled: false` or `granularity: lifecycle` |
| Debugging production issue | Start with `rows`. Use `full` only where permitted and approved for the call content. |

## Event Reference

### Lifecycle Events

| Event | When Emitted | Key Fields |
|-------|--------------|------------|
| `RunStarted` | Pipeline begins | `config_hash`, `source_plugin`, `rate_limit_policy` |
| `RunFinished` | Pipeline finishes | `status`, `row_count`, `duration_ms` |
| `PhaseChanged` | Phase transition | `phase`, `action` |
| `ResourceCleanupFailed` | Plugin resource cleanup fails | `component`, `resource`, `error_type`, `suppressed` |
| `EngineSpanCompleted` | Engine span closes - `run` and `source` spans at `lifecycle`, the remaining span names at `rows` | `name`, `started_at`, `span_id`, `parent_span_id`, `status` |

`rate_limit_policy` summarizes the defaults and configured services.
If `truncated` is true, inspect `runs.rate_limit_policy_json` in Landscape
for the full policy. The OTLP exporter uses separate `rate_limit_*`
attributes, including `rate_limit_truncated`.

### Row-Level Events

| Event | When Emitted | Key Fields |
|-------|--------------|------------|
| `RowCreated` | Source emits row | `row_id`, `token_id`, `content_hash` |
| `TransformCompleted` | Transform finishes | `node_id`, `plugin_name`, `status`, `duration_ms` |
| `GateEvaluated` | Gate routes row | `routing_mode`, `destinations` |
| `TokenCompleted` | Token reaches terminal | `outcome`, `sink_name` |
| `FieldResolutionApplied` | Source field resolution recorded | `source_plugin`, `field_count`, `normalization_version` |

### External Call Events

| Event | When Emitted | Key Fields |
|-------|--------------|------------|
| `ExternalCallCompleted` | LLM/HTTP/SQL call finishes | `call_type`, `provider`, `status`, `latency_ms`, `limiter_wait_ms`, `token_usage` |

`latency_ms` measures provider time. `limiter_wait_ms` measures time spent
waiting for capacity, including a wait that ends in refusal. Unmeasured
values are null. Zero is a measured value. The Web operator histograms
`external_call.latency` and `external_call.limiter_wait` report seconds
and omit unmeasured values.
