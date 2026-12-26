# Boolean Routing Example

Demonstrates a simple gate that routes rows by approval status and keeps gate errors separately.

## What This Shows

A CSV source feeds rows through a boolean gate that checks `row['approved'] == 'true'`. Approved rows go to one sink, rejected rows to another.

```
source ─(gate_in)─> [approval_check] ─┬─ approved.csv
                                       ├─ rejected.csv
                                       └─ gate_errors.csv  (on_error)
```

Every gate requires `on_error`. If the gate cannot choose a route,
`on_error: gate_errors` keeps that row's original values in `gate_errors.csv`.
The other rows continue. Every row in this example has a route.

## Running

```bash
elspeth run --settings examples/boolean_routing/settings.yaml --execute
```

## Output

- `output/approved.csv` — Rows where `approved == 'true'`
- `output/rejected.csv` — Rows where `approved != 'true'`
- `output/gate_errors.csv` — Rows the gate cannot route. Every row here has a route, so the file is not written

## Key Concepts

- **Config-driven gates**: Routing is declared in YAML via `condition`, `routes`, and `on_error`, no plugin code needed
- **Binary routing**: A successful decision sends the row to `approved` or `rejected`
- **Expression evaluation**: `row['approved'] == 'true'` is parsed by the AST-based expression parser (no `eval`)
