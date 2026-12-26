# Threshold Gate Example

A single numeric threshold splits transactions into two groups. A separate sink keeps gate errors.

## What This Shows

A CSV source feeds rows through a gate that checks `row['amount'] > 1000`. The two routes separate high and normal amounts.

```
source ─(gate_in)─> [amount_threshold] ─┬─ high_values.csv  (amount > 1000)
                                         ├─ normal.csv       (amount <= 1000)
                                         └─ gate_errors.csv  (on_error)
```

Every gate requires `on_error`. If the gate cannot choose a route,
`on_error: gate_errors` keeps that row's original values in `gate_errors.csv`.
The other rows continue. Every row in this example has a route.

## Running

```bash
elspeth run --settings examples/threshold_gate/settings.yaml --execute
```

## Output

- `output/high_values.csv` — Rows where `amount > 1000`
- `output/normal.csv` — Rows where `amount <= 1000`
- `output/gate_errors.csv` — Rows the gate cannot route. Every row here has a route, so the file is not written

## Key Concepts

- **Minimal gate**: The simplest routing pattern — one condition, two routes and an error sink
- **Config-driven**: No plugin code needed; the gate is pure YAML configuration
- **Deterministic routing**: Each decision sends the row to `high_values` or `output`

## See Also

- [`threshold_gate_container`](../threshold_gate_container/) — The same pipeline packaged for Docker
- [`boolean_routing`](../boolean_routing/) — String-based boolean routing
- [`deep_routing`](../deep_routing/) — Complex multi-level gate cascades
