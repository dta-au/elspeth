# Rate-Limited LLM Example

Demonstrates rate limiting on external API calls to prevent flooding upstream services.

## What This Shows

A sentiment analysis pipeline with the `rate_limit` configuration section capping API calls to 30 requests per minute. Uses ChaosLLM so no real API key is needed.

```
source ─(source_out)─> llm (30 req/min) ─┬─ results.json
                                         └─ quarantined.json
```

## Prerequisites

Set the fingerprint key in the pipeline terminal and start ChaosLLM in a separate terminal:

```bash
export ELSPETH_FINGERPRINT_KEY="$(
  .venv/bin/python -c 'import secrets; print(secrets.token_hex(32))'
)"

# In the server terminal
chaosllm serve --port 8199 --preset=realistic --workers=1 --no-burst
```

`ELSPETH_FINGERPRINT_KEY` protects the audit fingerprint of the fake inline
token. It is not an OpenRouter credential: the configured endpoint is the
local server at `127.0.0.1`, and no request leaves the machine.

## Running

```bash
elspeth run --settings examples/rate_limited_llm/settings.yaml --execute
```

## Output

- `output/results.json` — Enriched rows with sentiment analysis (JSONL)
- `output/quarantined.json` — Rows with non-retryable errors or exhausted retries

The realistic preset is stochastic. Row-level retry exhaustion produces a
`PARTIAL` run and process exit 1 after error routing. `--no-burst` turns off
the preset's opening fault burst (half the requests rate limited for the first
five seconds), which would otherwise land on runtime preflight and its
retries. Steady-state faults still reach every call; if all preflight
attempts fault, the run stops before source ingestion; rerun the example to
exercise the row-level rate-limited path.

## Rate Limit Configuration

The example uses 30 requests per minute and no cap on waiting for capacity.
The provider's 10-second timeout excludes that wait. To try a cap, replace
the `rate_limit` section with the following settings. The `openrouter`
service inherits 30 requests per minute and waits at most 15 seconds per
acquisition.

```yaml
rate_limit:
  enabled: true
  default_requests_per_minute: 30
  services:
    openrouter:
      limiter_wait_seconds: 15
```

If capacity is still unavailable, `limiter_wait_exceeded` routes a transform
row to `quarantine` without retrying. A preflight refusal stops the run.
Check `calls.limiter_wait_ms` and `calls.latency_ms` in the audit store to
distinguish the wait from provider time.

### Options

| Field | Default | Description |
|-------|---------|-------------|
| `enabled` | `true` | Enable/disable rate limiting |
| `default_requests_per_minute` | `200` | Rate for services without an explicit rate |
| `default_limiter_wait_seconds` | `null` | Positive finite wait cap in seconds, or no cap |
| `persistence_path` | `null` | SQLite path for cross-process rate limits |
| `services` | `{}` | Override `requests_per_minute` and `limiter_wait_seconds` independently |

### When to Use

- **Always** when calling external APIs in production
- **Especially** with pooled execution (`pool_size > 1`) where concurrent workers can easily exceed API quotas
- **Cross-process**: Set `persistence_path` when running multiple pipeline instances against the same API

## Key Concepts

- **Sliding window**: Uses per-minute rolling window (not fixed windows)
- **Thread-safe**: Safe with pooled/concurrent execution
- **Per-service**: Different APIs can have different limits
- **Transparent**: Rate limiting is applied automatically — transforms don't need to know about it

## See Also

- [`chaosllm_sentiment`](../chaosllm_sentiment/) — Sentiment pipeline with the default rate limit, for comparison
- [`openrouter_sentiment`](../openrouter_sentiment/) — Real OpenRouter API (bring your own key)
