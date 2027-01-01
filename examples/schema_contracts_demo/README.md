# Schema Contracts Demo

This example demonstrates ELSPETH's **Unified Schema Contracts** feature with automatic header normalization.

## The Problem

Real-world CSV files often have messy headers:

```csv
Customer ID!!,  Amount (USD)  ,Transaction Date/Time,Status [Active/Inactive],NOTES & Comments
```

These can't be used directly as Python identifiers or dictionary keys without careful handling.

## The Solution: Schema Contracts

ELSPETH's schema contracts automatically:

1. **Normalize headers** to Python-safe identifiers:
   - `Customer ID!!` → `customer_id`
   - `  Amount (USD)  ` → `amount_usd`
   - `Transaction Date/Time` → `transaction_date_time`
   - `Status [Active/Inactive]` → `status_active_inactive`
   - `NOTES & Comments` → `notes_comments`

2. **Preserve original names** in the audit trail for compliance and debugging

3. **Use declared types** for the six fields in the flexible source schema

4. **Enable dual-name access** via `PipelineRow`:
   ```python
   row["customer_id"]        # Works (normalized)
   row["Customer ID!!"]      # Also works (original)
   ```

## Running the Example

```bash
umask 077
elspeth run -s examples/schema_contracts_demo/settings.yaml --execute
```

With the `mcp` extra from [Quick Start](../README.md#quick-start), configure an
[MCP client](../../docs/guides/landscape-mcp-analysis.md) to launch this command.
Ask the client to call the tools below.

```bash
elspeth-mcp --database sqlite:///examples/schema_contracts_demo/runs/audit.db
```

## MCP Analysis

After running, use these MCP tools to explore the contract:

```
> get_run_contract("<run_id>")
{
  "mode": "FLEXIBLE",
  "locked": true,
  "fields": [
    {"normalized_name": "customer_id", "original_name": "Customer ID!!", "python_type": "str"},
    {"normalized_name": "amount_usd", "original_name": "  Amount (USD)  ", "python_type": "float"},
    {"normalized_name": "status_active_inactive", "original_name": "Status [Active/Inactive]", "python_type": "str"},
    ...
  ]
}

> explain_field("<run_id>", "amount_usd")
{
  "normalized_name": "amount_usd",
  "original_name": "  Amount (USD)  ",
  "python_type": "float",
  "source": "declared",
  "contract_mode": "FLEXIBLE"
}
```

## Key Files

| File | Purpose |
|------|---------|
| `input.csv` | CSV with intentionally crazy headers |
| `settings.yaml` | Pipeline with typed schema validation |
| `output/processed.csv` | Regular transactions (< $500) |
| `output/high_value.csv` | High-value transactions (>= $500) |
| `runs/audit.db` | Landscape audit trail with contract records |

## What Gets Recorded

The audit trail stores:

1. **Run-level contract**: Source schema with all field mappings
2. **Node contracts**: Input/output contracts per transform
3. **Validation errors**: Contract violation details if any rows fail validation

This enables complete field provenance tracing: "Why did field X have value Y?"
