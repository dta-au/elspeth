# Troubleshooting Guide

This guide covers common errors and their solutions when running ELSPETH pipelines.

## Table of Contents

- [Common Errors](#common-errors)
  - [Secret Fingerprinting Errors](#secret-fingerprinting-errors)
  - [Plugin Errors](#plugin-errors)
  - [API Authentication Errors](#api-authentication-errors)
- [Pipeline Issues](#pipeline-issues)
  - [Pipeline Hangs or Times Out](#pipeline-hangs-or-times-out)
  - [Row Processing Failures](#row-processing-failures)
- [Database Issues](#database-issues)
  - [Database Connection Refused](#database-connection-refused)
  - [Database Locked](#database-locked)
- [Docker-Specific Issues](#docker-specific-issues)
  - [File Not Found Errors](#file-not-found-errors)
  - [Permission Denied on Output](#permission-denied-on-output)
  - [Health Check Fails in Kubernetes](#health-check-fails-in-kubernetes)
- [Configuration Issues](#configuration-issues)
  - [YAML Parsing Errors](#yaml-parsing-errors)
  - [Schema Validation Failures](#schema-validation-failures)
- [Web Composer](#web-composer)
  - [A Composer proposal was not accepted](#a-composer-proposal-was-not-accepted)
  - [Wiring validation failed](#wiring-validation-failed)
  - [Source schema or blob interpretation looks wrong](#source-schema-or-blob-interpretation-looks-wrong)

---

## Common Errors

### Secret Fingerprinting Errors

#### Error: "Secret field found but ELSPETH_FINGERPRINT_KEY is not set"

**Cause:** Your configuration contains API keys or secrets, but ELSPETH cannot fingerprint them without the fingerprint key.

**Solution:**

Option 1 - Set the fingerprint key (recommended for production):
```bash
export ELSPETH_FINGERPRINT_KEY="$(openssl rand -hex 32)"
```

Persist the generated value in your approved secret store. For local
development, an untracked `.env` in the folder you start from can hold the
locally generated value:
```bash
ELSPETH_FINGERPRINT_KEY=fake_replace_with_generated_value_for_docs_only
```

Option 2 - Allow raw secrets (development only):
```bash
export ELSPETH_ALLOW_RAW_SECRETS=true
```

**Docker:**
```bash
docker run --rm \
  -v "$(pwd)/config:/app/config:ro" \
  -v "$(pwd)/input:/app/input:ro" \
  -v "$(pwd)/output:/app/output" \
  -v "$(pwd)/data:/app/data" \
  -e ELSPETH_FINGERPRINT_KEY="${ELSPETH_FINGERPRINT_KEY:?generate and export the fingerprint key}" \
  ghcr.io/dta-au/elspeth:${IMAGE_TAG:?set IMAGE_TAG to an exact published tag} \
  run --settings /app/config/pipeline.yaml --execute
```

---

### Plugin Errors

#### Error: "Unknown plugin: xyz"

**Cause:** The plugin name in your configuration doesn't match any registered plugin.

**Solution:**

1. Check available plugins:
   ```bash
   elspeth plugins list
   ```

2. Verify the plugin name is spelled correctly (names are case-sensitive)

3. Ensure you have the correct optional dependencies installed:
   ```bash
   # For LLM plugins
   uv sync --frozen --extra llm

   # For all plugins
   uv sync --frozen --all-extras
   ```

---

### API Authentication Errors

#### Error: HTTP 401 Unauthorized or 403 Forbidden

For a model step, a 401 at the start of a new run stops it immediately.
A continued run repeats its start-up checks until the key is accepted or
you stop the run. During processing, each row waits up to
`max_capacity_retry_seconds` (one hour by default). If the service still
refuses the key at that limit, the row goes to `on_error`.
The run keeps its original key. A 403 does not start this wait.
See [model service waits and the limits for sources and gateways](../reference/configuration.md#llm-transform-llm).

**Cause:** Invalid or missing API credentials for external services (LLM providers, Azure services, etc.).

**Solution:**

1. Check that the `.env` file in the folder you start from has the correct API key:
   ```bash
   OPENROUTER_API_KEY=fake_openrouter_key_for_docs_only
   AZURE_OPENAI_API_KEY=fake_azure_openai_key_for_docs_only
   ```

   Replace the obvious documentation-only values from your approved secret
   store; never commit the resulting `.env`.

2. Verify the key is valid and not expired

3. Check which file was loaded. The command prints its path to stderr:
   ```text
   Environment loaded from /path/to/.env
   ```

4. Without that line nothing was loaded. Start from the folder that holds the
   `.env`, or name the file:
   ```bash
   elspeth --env-file /path/to/.env run -s settings.yaml --execute
   ```

5. For Azure services, verify your resource endpoint is correct:
   ```yaml
   transforms:
     - plugin: llm
       options:
         provider: azure
         endpoint: "https://example-resource.openai.azure.com"
         deployment_name: "example-deployment"
   ```

---

### LLM Transform Errors

#### Error: `missing_output_field` in error_json

**Cause:** The LLM returned valid JSON, but a required output field was not present in the response. This commonly happens when the LLM generates a response that doesn't match the expected schema.

**Example error_json:**
```json
{
  "reason": "missing_output_field",
  "query_name": "classify",
  "field": "category"
}
```

**Solution:**

1. Check your prompt template — ensure it instructs the LLM to include the required fields
2. Use Landscape MCP `get_calls` with the node state ID to find `response_ref`. Inspect the recorded response in the payload store if available — the error reason deliberately carries no response content, because the response can echo row data
3. Consider adding few-shot examples to your prompt to guide the output format
4. If the field is genuinely optional, remove it from `output_fields` in your query spec

#### Error: `content_filtered` in error_json

**Cause:** The provider reported a `CONTENT_FILTER` finish reason, which can accompany nonblank content. A blank completion with a content-filter finish reason or explicit refusal raises a filtered-completion call error; one with `finish_reason: length` is classified as an exhausted output budget; one without those signals is an unexplained empty completion. A `tool_calls` response is unsupported.

**Solution:**

1. Review the prompt being sent — check for content that might trigger safety filters
2. Check the provider's content policy documentation
3. For Azure OpenAI, review the content filtering configuration on your deployment
4. The row follows the transform’s `on_error` route. Investigate via:
   ```bash
   elspeth explain --run <run_id> --database ./runs/audit.db
   ```

Blank-completion call errors produce a row reason of `llm_call_failed` in single-query transforms and `multi_query_failed` in multi-query transforms. The audited
LLM call records the empty completion as `ERROR` with its classified error.
Replay reproduces that error, including the unsupported tool-call verdict.
Older `SUCCESS` calls with blank content,
or response-bearing `ContentPolicyError` calls with null content, cannot be
replayed; run those pipelines live again to create compatible call evidence.

#### Error: `RuntimeError: langfuse ... not installed`

**Cause:** Langfuse tracing is configured in your pipeline YAML but the `langfuse` package is not installed. As of RC3.3, this fails fast instead of silently degrading.

**Solution:**
```bash
uv sync --frozen --extra llm --extra tracing-langfuse
```

---

## Pipeline Issues

### Pipeline Hangs or Times Out

**Cause:** Rate limiting, slow external APIs, or misconfigured timeouts.

**Solution:**

1. Check the run's rate limit policy and compare `limiter_wait_ms` with
   `latency_ms` in Landscape. A long wait for capacity can exceed a
   provider timeout. To bound each wait in a CLI pipeline, set a cap in
   the top-level `rate_limit` section. The default is 200 requests per minute
   per service with no wait cap. This example sets 60 and a 30-second cap.
   ```yaml
   rate_limit:
     default_requests_per_minute: 60
     default_limiter_wait_seconds: 30
   ```

2. If the error is `limiter_wait_exceeded`, check the service's rate
   and cap. Raising the provider timeout cannot help a request that was
   never sent. If provider latency is high, check the service's status
   and the plugin's request timeout.

3. Use verbose mode to identify the bottleneck:
   ```bash
   elspeth run -s settings.yaml --execute --verbose
   ```

4. Check external service status (OpenAI status page, Azure status, etc.)

---

### Row Processing Failures

**Cause:** Malformed data, schema mismatches, or transform errors.

**Solution:**

1. Check the audit database for error details. Set `ROW_ID` to the affected Landscape row ID:
   ```bash
   elspeth explain --run latest --row "$ROW_ID" --no-tui --database ./runs/audit.db
   ```

2. Look for quarantined rows:
   ```sql
   SELECT * FROM token_outcomes WHERE path = 'quarantined_at_source';
   ```

3. Validate your source data matches the expected schema

4. Use the MCP analysis server for detailed investigation:
   ```bash
   elspeth-mcp --database sqlite:///./runs/audit.db
   ```

---

## Database Issues

### Database Connection Refused

**Cause:** Database server not running, wrong connection string, or network issues.

**Solution:**

1. For SQLite, verify the path exists and is writable:
   ```bash
   ls -la ./runs/
   ```

2. For PostgreSQL, check the connection string:
   ```bash
   export DATABASE_URL="postgresql://<user>:<password>@localhost:5432/elspeth"  # secret-scan: allow-this-line
   ```

3. In Docker Compose, use service names not `localhost`:
   ```yaml
   environment:
     - DATABASE_URL=postgresql://<user>:<password>@db:5432/elspeth  # 'db' is the service name; secret-scan: allow-this-line
   ```

4. Verify the database server is running:
   ```bash
   # PostgreSQL
   pg_isready -h localhost -p 5432
   ```

---

### Database Locked

**Cause:** Multiple processes trying to write to SQLite simultaneously.

**Solution:**

1. Check which process holds the write lock. An active run waits for the lock and logs a warning.

2. For concurrent workloads, switch to PostgreSQL:
   ```yaml
   landscape:
     url: postgresql://<user>:<password>@localhost:5432/elspeth  # secret-scan: allow-this-line
   ```

3. After a crash, keep the database and its journal and WAL files together for recovery. See [Resume a failed run](../runbooks/resume-failed-run.md).

---

## Docker-Specific Issues

### File Not Found Errors

**Error:** `FileNotFoundError: /app/input/data.csv`

**Cause:** Volume not mounted or pipeline config uses wrong paths.

**Solution:**

1. Verify the volume is mounted correctly:
   ```bash
   docker run --rm --entrypoint ls \
     -v $(pwd)/input:/app/input:ro \
     ghcr.io/dta-au/elspeth:${IMAGE_TAG:?set IMAGE_TAG to an exact published tag} \
     /app/input
   ```

2. Ensure pipeline config uses container paths, not host paths:
   ```yaml
   # CORRECT - container path
   sources:
     primary:
       plugin: csv
       on_success: output
       options:
         path: /app/input/data.csv

   # WRONG - host path
   sources:
     primary:
       plugin: csv
       on_success: output
       options:
         path: /host/input/data.csv
   ```

---

### Permission Denied on Output

**Error:** `PermissionError: [Errno 13] Permission denied: '/app/output/results.csv'`

**Cause:** Output directory doesn't exist on host or has wrong permissions.

**Solution:**

1. Create the output directory on the host:
   ```bash
   mkdir -p ./output
   ```

2. Set appropriate permissions:
   ```bash
   sudo chown 1654:1654 ./output
   sudo chmod 0700 ./output
   ```

3. Verify the volume mount mode allows writing:
   ```bash
   # Mount without :ro (read-only)
   -v $(pwd)/output:/app/output  # Default is read-write
   ```

---

### Health Check Fails in Kubernetes

**Error:** Pod keeps restarting due to failed liveness probe.

**Cause:** Health check requires database connection that's not ready at startup.

**Solution:**

For the web server, use separate readiness and liveness probes with appropriate delays:

```yaml
readinessProbe:
  httpGet:
    path: /api/ready
    port: 8451
  initialDelaySeconds: 10
  periodSeconds: 5
livenessProbe:
  httpGet:
    path: /api/health
    port: 8451
  initialDelaySeconds: 30
  periodSeconds: 30
```

The readiness probe prevents traffic before the app is ready. The liveness probe restarts stuck containers but gives more time for initial startup.

---

## Configuration Issues

### YAML Parsing Errors

**Error:** `yaml.scanner.ScannerError: mapping values are not allowed here`

**Cause:** Indentation errors or invalid YAML syntax.

**Solution:**

1. Validate your YAML syntax:
   ```bash
   elspeth validate --settings settings.yaml
   ```

2. Common YAML mistakes:
   - Mixing tabs and spaces (use spaces only)
   - Incorrect indentation levels
   - Missing colons after keys
   - Unquoted special characters

3. Parse the file independently with the already locked PyYAML dependency:
   ```bash
   uv run --frozen python -c \
     'import pathlib, sys, yaml; yaml.safe_load(pathlib.Path(sys.argv[1]).read_text())' \
     settings.yaml
   ```

---

### Schema Validation Failures

**Error:** `ValidationError` with a per-field line such as `Field required` or
`Input should be a valid integer, unable to parse string as an integer`

**Cause:** Missing required configuration fields or wrong types.

**Solution:**

1. Run validation to see all errors:
   ```bash
   elspeth validate --settings settings.yaml
   ```

2. Check the configuration reference for required fields

3. Common issues:
   - Missing `sources` section
   - Missing `sinks` section
   - Plugin options with wrong types
   - Undefined environment variables in `${VAR}` syntax

---

## Web Composer

### A Composer proposal was not accepted

**Cause:** Composer asks the model to propose a pipeline change. ELSPETH
validates the proposal before committing it. A proposal stays pending when
validation fails, another tab changes the composition first, or an
interpretation card still needs review.

**Solution:**

1. Read the validation summary and the latest Composer turn. The rejected field,
   edge, plugin option, or interpretation card is usually named directly.
2. If an interpretation card is pending, open it, read the model rationale, and
   approve or revise it before trying to advance.
3. If the browser was open in multiple tabs, refresh the stale tab before
   trying again.
4. Rephrase the instruction with the missing constraint instead of
   forcing the same prompt through again.
5. If the same valid instruction repeatedly fails, open an issue with a
   sanitized reproduction. Include the validation text, ELSPETH
   version, and minimal pipeline shape. Do not attach raw chat history, blob
   contents, sample rows, secret references, tokens, PII, URLs, or
   organization-specific identifiers.

---

### Wiring validation failed

**Cause:** Proposed connections do not satisfy the graph or plugin contracts.

**Solution:**

1. Review the graph and the listed source, sink, and transform contracts.
2. Ask Composer to revise the wiring using the exact node names shown in the
   graph and the missing connection identified by validation.

---

### Source schema or blob interpretation looks wrong

**Cause:** A mismatch usually means the uploaded blob has the wrong MIME type,
the file has unusual CSV/JSON structure, or the model
interpreted the source intent too broadly.

**Solution:**

1. Inspect the displayed columns, sample values, and validation summary.
2. Revise the source through chat with the concrete correction: delimiter,
   header row, expected fields, URL/source type, or blob reference.
3. If the source is actually a remote document workflow, model it as a manifest
   source followed by `blob_fetch` and a parser transform such as
   `blob_csv_expand`, not as a new source plugin.

---

## Getting Help

If you're still stuck:

1. Run with verbose logging:
   ```bash
   elspeth run -s settings.yaml --execute --verbose
   ```

2. Check the audit database for detailed error context:
   ```bash
   elspeth explain --run latest --database ./runs/audit.db
   ```

3. Use the MCP analysis server for investigation:
   ```bash
   elspeth-mcp
   ```

4. For bug reports, include:
   - ELSPETH version (`elspeth --version`)
   - Python version (`python --version`)
   - Full error message and stack trace
   - Sanitized configuration or reproduction steps
   - Do not attach raw composer chat history; remove secrets, tokens, PII,
     blob contents, sample rows, URLs, and organization-specific identifiers

---

## See Also

- [User Manual](user-manual.md) - CLI commands and usage
- [Docker Deployment Guide](docker.md) - Container deployment
- [Environment Variables Reference](../reference/environment-variables.md) - Configuration options
