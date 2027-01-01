# Multi-Query Case Study Assessment Example

This example demonstrates the unified `llm` transform (with `provider: azure`), which
evaluates multiple case studies against multiple criteria in a single pipeline step.

This example sends case texts to Azure OpenAI, an external service.
Use only invented cases. Do not send real health or personal information.
The scores demonstrate the pipeline and provide no clinical advice.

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

Install the `llm` extra via [Quick Start](../README.md#quick-start). Load
`AZURE_OPENAI_ENDPOINT`, `AZURE_OPENAI_KEY`, `AZURE_OPENAI_DEPLOYMENT` and a
stable [fingerprint key](../../docs/reference/environment-variables.md#elspeth_fingerprint_key) from your secret store. Your subscription pays
for sending the case data to Azure OpenAI.

```bash
umask 077
: "${ELSPETH_FINGERPRINT_KEY:?load the saved key}"

# Run the pipeline
uv run elspeth run -s examples/multi_query_assessment/settings.yaml --execute
```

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
