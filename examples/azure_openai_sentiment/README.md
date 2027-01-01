# Azure OpenAI Sentiment Analysis Example

This example demonstrates using ELSPETH with the Azure OpenAI LLM transform to perform sentiment analysis on text data.

## What it does

1. Reads customer feedback text from `input.csv`
2. Sends each text through Azure OpenAI (using your deployed model)
3. Gets sentiment classification (positive/negative/neutral) with confidence scores
4. Writes enriched results to `output/results.json` (JSON Lines), and rows whose call failed to `output/quarantine.json`

## Prerequisites

Set `ELSPETH_FINGERPRINT_KEY` for audit fingerprints.

1. An Azure OpenAI resource with a deployed model (e.g., gpt-4o, gpt-4o-mini)
2. Set the environment variables:
   ```bash
   export AZURE_OPENAI_ENDPOINT="https://your-resource.openai.azure.com"
   export AZURE_OPENAI_KEY="your-api-key-here"
   export AZURE_OPENAI_DEPLOYMENT="your-gpt-deployment-name"
   export AZURE_OPENAI_API_VERSION="2024-10-21"
   ```

## Running the example

```bash
# From the repository root
uv run elspeth run -s examples/azure_openai_sentiment/settings.yaml --execute
```

## Settings variant with `pool_size`

One worker should process several rows of a run at the same time.
**Not yet met in 0.8.22:** Each worker takes its rows one after another.

`pool_size` sets how many questions about the **same row** are asked at the same
time. This example asks one question per row, so `settings_pooled.yaml` is not
faster than `settings.yaml`. It shows where the option goes:

```bash
uv run elspeth run -s examples/azure_openai_sentiment/settings_pooled.yaml --execute
```

**Key differences:**
- `pool_size: 3` - Up to 3 questions about one row at the same time
- Separate output: `output/results_pooled.csv` and audit: `runs/audit_pooled.db`
- A row whose call failed is discarded; the audit trail keeps it and the reason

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

Each output record contains the original columns plus:
- `sentiment_analysis` - The LLM's JSON response
- `sentiment_analysis_usage` - Token usage metadata
- `sentiment_analysis_model` - The deployment/model that responded

The hashes of the prompt template and of the fields that it could see (its
`required_input_fields`) are in the audit trail, not in the output.

## Azure OpenAI Setup

### Creating a deployment

1. Go to Azure Portal > Azure OpenAI > your resource
2. Navigate to "Model deployments"
3. Click "Create new deployment"
4. Select a model (e.g., `gpt-4o-mini` for cost-effective demos)
5. Name your deployment (this is your `AZURE_OPENAI_DEPLOYMENT`)

### Finding your endpoint

Your endpoint URL is in the Azure Portal:
- Azure OpenAI resource > "Keys and Endpoint"
- Format: `https://<your-resource-name>.openai.azure.com`

### API versions

Both settings files read the version from `AZURE_OPENAI_API_VERSION`. Without
`api_version` in the settings, the plugin uses `2024-10-21`.

See [Azure OpenAI API versions](https://learn.microsoft.com/en-us/azure/ai-services/openai/reference) for available versions.

## Comparison with OpenRouter

| Feature | Azure OpenAI | OpenRouter |
|---------|--------------|------------|
| Authentication | Azure API key + endpoint | OpenRouter API key |
| Model selection | Azure deployment name | Model string (e.g., `openai/gpt-4o`) |
| Rate limits | Per-deployment TPM/RPM | Per-account limits |
| Billing | Azure subscription | Pay-as-you-go |
| Best for | Enterprise, compliance, Azure ecosystem | Multi-provider access, prototyping |

## Audit trail

The default settings record the audit trail in `runs/audit.db` and the pooled variant uses `runs/audit_pooled.db`. Each database references its own payload directory under `runs/payloads/`. Together they record:
- Every input row processed
- The full LLM request (prompt, parameters)
- The full LLM response (content, tokens, latency)
- Content hashes for verification

Query the default run and its payloads:
```bash
uv run elspeth explain --run latest --settings examples/azure_openai_sentiment/settings.yaml --database examples/azure_openai_sentiment/runs/audit.db
```
