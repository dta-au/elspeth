# Multi-Query Case Study Assessment Example (OpenRouter)

This example demonstrates the unified `llm` transform (with `provider: openrouter`), which
evaluates multiple case studies against multiple criteria using OpenRouter's unified LLM API.

This example sends case texts to OpenRouter, an external service.
Use only invented cases. Do not send real health or personal information.
The scores demonstrate the pipeline and provide no clinical advice.

## Why OpenRouter?

OpenRouter provides access to **100+ LLM models** through a single API:
- **Anthropic**: Claude 3 Opus, Sonnet, Haiku
- **OpenAI**: GPT-4o, GPT-4 Turbo
- **Meta**: Llama 3.1 (8B, 70B, 405B)
- **Mistral**: Mistral Large, Mixtral
- **Google**: Gemini Pro
- And many more...

This means you can switch models by changing one line in your config.

## Configuration

- **2 case studies** per row (cs1, cs2)
- **5 criteria** (diagnosis, treatment, prognosis, risk, followup)
- **10 LLM queries per row** (2 × 5 matrix)
- **All queries run in parallel** (pool_size: 10)
- **All-or-nothing error handling** per row

## Input Format

CSV with columns:
- `user_id` - Unique identifier
- `cs1_background`, `cs1_symptoms`, `cs1_history` - Case study 1 data
- `cs2_background`, `cs2_symptoms`, `cs2_history` - Case study 2 data

See `input.csv` for sample data with medical case studies.

## Output Format

Original columns plus 20 assessment columns (5 criteria × 2 case studies × 2 fields):
- `cs1_diagnosis_score`, `cs1_diagnosis_rationale`
- `cs1_treatment_score`, `cs1_treatment_rationale`
- `cs1_prognosis_score`, `cs1_prognosis_rationale`
- `cs1_risk_score`, `cs1_risk_rationale`
- `cs1_followup_score`, `cs1_followup_rationale`
- `cs2_diagnosis_score`, `cs2_diagnosis_rationale`
- ... (same pattern for cs2)

Each query also adds `<query>_llm_response`, `<query>_llm_response_usage` and `<query>_llm_response_model`. Landscape records the template hash in the audit trail.

## Running

Set `ELSPETH_FINGERPRINT_KEY` for audit fingerprints.

```bash
# Set OpenRouter API key (get one at https://openrouter.ai/keys)
export OPENROUTER_API_KEY="sk-or-v1-..."

# Run the pipeline
uv run elspeth run -s examples/openrouter_multi_query_assessment/settings.yaml --execute
```

### Run with JSONL Change Journal

Enable the optional JSONL change journal for an append-only backup stream:

```bash
uv run elspeth run -s examples/openrouter_multi_query_assessment/settings_journal.yaml --execute
```

The journal is disabled by default. See [JSONL Change Journal](../../docs/reference/configuration.md#jsonl-change-journal) for configuration details.

## Model Selection

Change the model in `settings.yaml` to use different providers:

```yaml
# Best quality (Claude 3 Opus)
model: "anthropic/claude-3-opus"

# Balanced quality/speed (Claude 3.5 Sonnet) - DEFAULT
model: "anthropic/claude-3-5-sonnet"

# Fast and capable (GPT-4o)
model: "openai/gpt-4o"

# Cost-effective (Llama 3.1 70B)
model: "meta-llama/llama-3.1-70b-instruct"

# Budget option (Llama 3.1 8B)
model: "meta-llama/llama-3.1-8b-instruct"
```

See [OpenRouter Models](https://openrouter.ai/models) for the full list.

## Customization

### Adding More Case Studies

Add the new columns to the input CSV and source schema. Under `transforms[0].options.queries`, copy each `cs2_` entry to a `cs3_` entry and map its `input_fields` to the new columns.

### Adding More Criteria

Add a named query for each case study under `queries`, for example `cs1_safety` and `cs2_safety`. Copy the corresponding diagnosis query and change its `template` to describe the new criterion.

### Using Lookup Data

The `criteria_lookup.yaml` file contains weights and guidance for each criterion.
To use it, set `lookup_file: criteria_lookup.yaml` in the LLM options. For example, in a diagnosis query template:
```jinja2
Guidance: {{ lookup.DIAG.guidance }}
Weight: {{ lookup.DIAG.weight }}
```

## Comparison with Azure Version

Both examples use the unified `llm` plugin, with different provider settings and success sinks:

| Feature | `provider: azure` | `provider: openrouter` |
|---------|------------------|------------------------|
| API | Azure OpenAI SDK | HTTP REST API |
| Models | Azure-hosted OpenAI | 100+ providers |
| Auth | API Key | API Key |
| Rate Limits | Per-deployment | Per-account |
| Error Codes | SDK exceptions | HTTP status codes |

Both configurations use identical:
- Named queries (one per case study and criterion)
- Template rendering with `{{ row.input_1 }}`, `{{ row.input_2 }}` and `{{ row.input_3 }}`
- Output mapping (JSON field → column suffix)
- Pooled parallel execution with AIMD retry
- All-or-nothing row semantics
