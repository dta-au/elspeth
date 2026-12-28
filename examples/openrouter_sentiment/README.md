# OpenRouter Sentiment Analysis Example

This example demonstrates using ELSPETH with the unified `llm` transform (provider: `openrouter`) to perform sentiment analysis on text data.

## What it does

1. Reads customer feedback text from `input.csv`
2. Sends each text through OpenRouter (using GPT-4o-mini by default)
3. Gets sentiment classification (positive/negative/neutral) with confidence scores
4. Writes enriched results as JSON Lines to `output/results.json`

## Prerequisites

Set `ELSPETH_FINGERPRINT_KEY` for audit fingerprints.

1. Get an OpenRouter API key from https://openrouter.ai/
2. Set the environment variable:
   ```bash
   export OPENROUTER_API_KEY="your-api-key-here"
   ```

## Running the example

```bash
# From the repository root
uv run elspeth run -s examples/openrouter_sentiment/settings.yaml --execute
```

## Pooled (Multi-threaded) Execution

For higher throughput with larger datasets, use the pooled variant which processes multiple rows concurrently:

```bash
uv run elspeth run -s examples/openrouter_sentiment/settings_pooled.yaml --execute
```

**Key differences:**
- `pool_size: 3` - Processes 3 rows concurrently instead of sequentially
- **AIMD throttling** - Automatically backs off on rate limits (HTTP 429), then gradually increases concurrency
- **Order preservation** - Results maintain submission order despite concurrent processing
- Separate output: `output/results_pooled.json` and audit: `runs/audit_pooled.db`

**When to use pooled execution:**
- Large datasets (100+ rows) where sequential processing is slow
- When you have API quota headroom for concurrent requests
- Production workloads where throughput matters

**Configuration options:**
```yaml
pool_size: 3                      # Number of concurrent workers
max_dispatch_delay_ms: 5000       # Maximum backoff delay (optional)
max_capacity_retry_seconds: 60    # Wait 1 to 3600 seconds for service capacity (default 3600)
```

## Output

Each JSON Lines output record contains the original columns plus:
- `sentiment_analysis` - The LLM's JSON response
- `sentiment_analysis_usage` - Token usage metadata
- `sentiment_analysis_model` - The actual model that responded

Landscape records the template and variables hashes in the audit trail.

## Changing the model

Edit `settings.yaml` and change the `model` field. Popular options:
- `openai/gpt-4o-mini` - Fast, cheap, good for demos
- `anthropic/claude-haiku-4.5` - Fast, cheap Anthropic option
- `anthropic/claude-3-sonnet` - Better quality, moderate cost
- `openai/gpt-4o` - High quality, higher cost

See https://openrouter.ai/models for all available models.

**Comparison of execution modes:**

| Mode | Config | Behavior |
|------|--------|----------|
| Sequential | `settings.yaml` | Process 1 row at a time (simple, slow) |
| Pooled | `settings_pooled.yaml` | Stream rows through concurrent workers |

## Audit trail

The default settings record the audit trail in `runs/audit.db` and the pooled variant uses `runs/audit_pooled.db`. Each database references its own payload directory under `runs/payloads/`. Together they record:
- Every input row processed
- The full LLM request (prompt, parameters)
- The full LLM response (content, tokens, latency)
- Content hashes for verification

Query the default run and its payloads:
```bash
uv run elspeth explain --run latest --settings examples/openrouter_sentiment/settings.yaml --database examples/openrouter_sentiment/runs/audit.db
```
