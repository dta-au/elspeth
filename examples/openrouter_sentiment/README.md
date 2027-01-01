# OpenRouter Sentiment Analysis Example

This example demonstrates using ELSPETH with the unified `llm` transform (provider: `openrouter`) to perform sentiment analysis on text data.

## What it does

1. Reads customer feedback text from `input.csv`
2. Sends each text through OpenRouter (using GPT-4o-mini by default)
3. Gets sentiment classification (positive/negative/neutral) with confidence scores
4. Writes enriched results as JSON Lines to `output/results.json`

## Prerequisites

Follow the [OpenRouter setup](../README.md#openrouter-llm-real-api--requires-openrouter_api_key) before sending feedback for paid analysis.

## Running the example

```bash
# From the repository root
uv run elspeth run -s examples/openrouter_sentiment/settings.yaml --execute
```

## Settings variant with `pool_size`

One worker should process several rows of a run at the same time.
**Not yet met in 0.8.22:** Each worker takes its rows one after another.

`pool_size` sets how many questions about the **same row** are asked at the same
time. This example asks one question per row, so `settings_pooled.yaml` is not
faster than `settings.yaml`. It shows where the option goes:

```bash
uv run elspeth run -s examples/openrouter_sentiment/settings_pooled.yaml --execute
```

**Key differences:**
- `pool_size: 3` - Up to 3 questions about one row at the same time
- Separate output: `output/results_pooled.json` and audit: `runs/audit_pooled.db`

**When `pool_size` helps:** when a step asks several independent questions about each
row (`queries`), as in
[`openrouter_multi_query_assessment`](../openrouter_multi_query_assessment/).

**Configuration options:**
```yaml
pool_size: 3                      # Questions about one row asked at the same time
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

Both settings files use `openai/gpt-4o-mini`. Use a model in ELSPETH’s built-in catalogue. Check the [model list and prices](https://openrouter.ai/models) before changing `model`.

**Comparison of execution modes:**

| Mode | Config | Behavior |
|------|--------|----------|
| Default | `settings.yaml` | One row at a time, one question at a time |
| `pool_size` | `settings_pooled.yaml` | One row at a time, up to 3 questions about it at once |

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
