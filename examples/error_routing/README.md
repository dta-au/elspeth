# Error Routing Example

Demonstrates explicit `on_success` / `on_error` wiring across a multi-gate pipeline with content filtering.

## What This Shows

A deal processing pipeline where a content filter diverts blocked rows to a quarantine sink, then amount-based and category-based gates split surviving rows across three output sinks.

```
source ─(raw)─> content_filter ─┬─(clean)─> truncate_notes ─(trimmed)─> [amount_gate] ─┬─ high_value ─> [category_gate] ─┬─ enterprise
                                │                                                      │                                 └─ commercial
                                │                                                      └─ standard
                                └─(on_error)─> quarantine
```

Both gates require `on_error`. If either gate cannot choose a route,
`on_error: quarantine` keeps that row as it reached the gate in
`quarantine.csv`. The other deals continue.

## Running

```bash
elspeth run --settings examples/error_routing/settings.yaml --execute
```

The packaged fixture deliberately contains four blocked-content rows. They are
recorded as transform failures, routed to `quarantine.csv`, and make the run
end `PARTIAL` with process exit 1. This is the expected demonstration result:
all 17 inputs still reach exactly one terminal sink.

## Output

Results appear in `output/`:
- `enterprise_deals.csv` — High-value enterprise deals
- `commercial_deals.csv` — High-value non-enterprise deals
- `standard_deals.csv` — Deals under $10,000
- `quarantine.csv` — Blocked deals and rows a gate cannot route

## Key Concepts

- **on_error routing**: Blocked rows are routed to a quarantine sink, not silently dropped
- **Declarative wiring**: Every edge is explicitly named (`raw`, `clean`, `trimmed`, etc.)
- **No silent drops**: Every row reaches exactly one terminal sink
- **Audit completeness**: The routing decision for every row is recorded in the Landscape
