# ChaosLLM Endurance Test Example

Demonstrates the `llm` transform (multi-query strategy) under sustained fault injection using ChaosLLM.

## What This Shows

A medical assessment pipeline processes case studies against multiple evaluation criteria (diagnosis, treatment, prognosis, risk, follow-up). Each row generates N x M LLM calls (case studies x criteria) with a pool of 30 concurrent workers. ChaosLLM injects realistic failures to stress-test retry logic and error handling.

```
source ─(source_out)─> llm ─┬─(output)─> results.csv
                            └─(on_error)─> quarantined.json
```

## Prerequisites

For a manual run, start the ChaosLLM server in a separate terminal. Set the fingerprint key in the pipeline terminal. The convenience script handles both steps itself.

```bash
export ELSPETH_FINGERPRINT_KEY="$(
  .venv/bin/python -c 'import secrets; print(secrets.token_hex(32))'
)"

# In the server terminal
chaosllm serve --port 8199 --config examples/chaosllm_endurance/chaos_config.yaml --workers=1
```

This key protects the audit fingerprint of the fake inline ChaosLLM token; it
is not a provider credential. The convenience script generates a
process-scoped value automatically. Manual runs need the export above.

## Running

```bash
# Using the convenience script (starts ChaosLLM + runs pipeline)
./examples/chaosllm_endurance/run.sh

# Bounded dogfood smoke: 20 rows = 200 mock LLM calls
CHAOSLLM_ENDURANCE_ROWS=20 ./examples/chaosllm_endurance/run.sh

# Or manually, after generating the input
.venv/bin/python -m scripts.generate_test_data multi --rows 10000 --case-studies 2 --fields-per-cs 3 --output examples/chaosllm_endurance/input.csv --seed 42
elspeth run --settings examples/chaosllm_endurance/settings.yaml --execute
```

Bounded smoke runs write a separate `input.<rows>.csv` and export
`CHAOSLLM_ENDURANCE_INPUT_PATH` for the pipeline, so they do not replace the
default `input.csv`. The script also regenerates whichever input file it is
about to use when the on-disk row count does not match `CHAOSLLM_ENDURANCE_ROWS`.

The full default run is an endurance workload: 10,000 rows expand to 100,000
mock LLM calls before retries. Do not use the full run as an ordinary examples
dogfood gate. For release dogfood, run the bounded smoke form above or capture a
few minutes of clean interruption/retry behavior against the ChaosLLM server.

The configured faults deliberately include retry-exhausting responses. A
bounded run may therefore end `PARTIAL` with process exit 1 after routing rows
to `quarantined.json`; acceptance means all source rows reach either the result
or quarantine sink with the failure reasons retained in Landscape.

## Output

- `output/results.csv` — Scored assessments with per-criterion scores and rationales
- `output/quarantined.json` — Rows with non-retryable errors or exhausted retries

## Key Concepts

- **Multi-query transform**: Each input row generates multiple LLM calls (2 case studies x 5 criteria = 10 calls per row)
- **Pooled execution**: `pool_size: 30` lets all LLM calls of one row run at the same time
- **Retry resilience**: The engine allows 5 attempts with exponential backoff (0.5s initial, 10s max, base 2.0). The pool retries individual queries with adaptive backoff
- **Template-driven prompts**: Jinja2 templates with `row.input_1`, `row.input_2`, etc.
- **Structured output mapping**: LLM JSON responses mapped to typed columns (`score` as integer, `rationale` as string)
