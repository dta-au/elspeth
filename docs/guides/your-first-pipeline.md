# Your First Pipeline

Build and run an ELSPETH pipeline from the CLI, the browser, or Docker.
The CLI and Docker paths require no external APIs. The Web UI path uses the
same runtime and audit model, and uses the Web Composer when you want browser
authoring and execution.

---

## What You'll Build

A transaction routing pipeline that:
1. **Reads** transaction data from a CSV file
2. **Routes** high-value transactions (amount > $1000) to a separate file
3. **Records** every routing decision in an audit trail

```
input.csv → [threshold gate] ┬→ normal.csv (amount ≤ 1000)
                             ├→ high_values.csv (amount > 1000)
                             └→ gate_errors.csv (no decision)
```

By the end, you'll have a complete audit trail showing why Bob's $1500 transaction was routed to `high_values.csv`.

---

## Prerequisites

Choose your environment:

| Environment | Requirements |
|-------------|--------------|
| **Local Python** | Python 3.14, uv package manager |
| **Web UI** | Python 3.14, uv, Node.js 24, npm 11, `webui` extra, local auth user |
| **Docker** | Docker installed and running |

---

## Option A: Running Locally (Python)

### Step 1: Install ELSPETH

```bash
# Clone the repository
git clone https://github.com/dta-au/elspeth.git
cd elspeth

# Create the locked virtual environment and install
uv sync --frozen --extra dev
source .venv/bin/activate

# Verify installation
elspeth --version
```

### Step 2: Explore the Example

The example is already set up in `examples/threshold_gate/`. Let's look at what's there:

```bash
ls examples/threshold_gate/
```

```
README.md       # Notes on what this example shows
input.csv       # Source data
output/         # Results
runs/           # Audit trail storage
settings.yaml   # Pipeline configuration
```

**Input data** (`examples/threshold_gate/input.csv`):

```csv
id,name,amount,category
1,Alice,500,retail
2,Bob,1500,wholesale
3,Charlie,250,retail
4,Diana,3000,wholesale
5,Eve,750,retail
6,Frank,2000,corporate
7,Grace,100,retail
8,Henry,5000,corporate
```

**Expected routing:**
- Alice, Charlie, Eve, Grace → `normal.csv` (amount ≤ 1000)
- Bob, Diana, Frank, Henry → `high_values.csv` (amount > 1000)

### Step 3: Understand the Configuration

Open `examples/threshold_gate/settings.yaml`:

```yaml
# SENSE: Where data comes from
sources:
  primary:
    plugin: csv
    on_success: gate_in             # Route validated rows to the gate
    options:
      path: examples/threshold_gate/input.csv
      schema:
        mode: fixed
        fields:
          - "id: int"
          - "name: str"
          - "amount: int"
          - "category: str"
      on_validation_failure: discard

# DECIDE: How to route rows
gates:
  - name: amount_threshold
    input: gate_in                  # Receive rows from source
    condition: "row['amount'] > 1000"
    routes:
      "true": high_values           # High amounts → high_values sink
      "false": output               # Normal amounts → output sink
    on_error: gate_errors

# ACT: Where data goes
sinks:
  gate_errors:
    plugin: csv
    on_write_failure: discard
    options:
      path: examples/threshold_gate/output/gate_errors.csv
      schema: {mode: observed}
  output:
    plugin: csv
    on_write_failure: discard
    options:
      path: examples/threshold_gate/output/normal.csv
      schema:
        mode: fixed
        fields:
          - "id: int"
          - "name: str"
          - "amount: int"
          - "category: str"
  high_values:
    plugin: csv
    on_write_failure: discard
    options:
      path: examples/threshold_gate/output/high_values.csv
      schema:
        mode: fixed
        fields:
          - "id: int"
          - "name: str"
          - "amount: int"
          - "category: str"

# Audit trail
landscape:
  url: sqlite:///examples/threshold_gate/runs/audit.db
payload_store:
  base_path: examples/threshold_gate/runs/payloads
```

**Key concepts:**

| Section | Purpose |
|---------|---------|
| `sources` | **SENSE** - Load data from CSV, validate schema |
| `gates` | **DECIDE** - Route based on condition |
| `sinks` | **ACT** - Write to output files |
| `landscape` | **AUDIT** - Record everything |
| `payload_store` | **AUDIT** - Keep the recorded payloads |

**One payload folder per database:** A payload folder belongs to one audit database. When you write a second pipeline with its own `landscape.url`, give it its own `payload_store.base_path` too. Keep the pair together. See [payload storage](../runbooks/database-maintenance.md#payload-retention).

**Gate errors:** Every gate needs `on_error`. If the comparison fails or the
result has no matching route, only that row goes to `gate_errors.csv`, with
its original values. Other rows continue. With some successes the run ends
`completed_with_failures` (exit 1). All eight rows here have a numeric amount.

**DAG wiring:** Notice `on_success: gate_in` on the source and `input: gate_in` on the gate — these connect pipeline stages by name. Each node declares where it sends rows (`on_success`) and where it receives them (`input`). Sinks require `on_write_failure` to declare what happens if a write fails (`discard` drops the row).

### Step 4: Run the Pipeline

```bash
# Validate configuration first
elspeth validate --settings examples/threshold_gate/settings.yaml

# Execute the pipeline
elspeth run --settings examples/threshold_gate/settings.yaml --execute
```

**Expected output:**

```
[DATABASE] Connecting...
Rate limits: 200/min default, no wait cap; 0 services configured
[DATABASE] ✓ Completed in 0.18s
[GRAPH] Building...
[GRAPH] ✓ Completed in 0.00s
[SOURCE] Initializing → csv...
[SOURCE] ✓ Completed in 0.00s
[PROCESS] Processing...
  Processing: 8 rows | 20 rows/sec | ✓8 ✗0 ⚠0 ↪8 ↯0
[PROCESS] ✓ Completed in 0.41s

✓ Run COMPLETED: 8 rows processed | ✓8 succeeded | ✗0 failed | ⚠0 quarantined | →8 routed (output:4, high_values:4) | 0.43s total
```

Timings, the number of `Processing:` progress lines, and the order of the sinks
in the routed summary vary between runs. The audit trail is written to the
`landscape.url` path from the configuration - here
`examples/threshold_gate/runs/audit.db`.

### Step 5: Check the Results

```bash
# Normal transactions (≤ $1000)
cat examples/threshold_gate/output/normal.csv
```

```csv
id,name,amount,category
1,Alice,500,retail
3,Charlie,250,retail
5,Eve,750,retail
7,Grace,100,retail
```

```bash
# High-value transactions (> $1000)
cat examples/threshold_gate/output/high_values.csv
```

```csv
id,name,amount,category
2,Bob,1500,wholesale
4,Diana,3000,wholesale
6,Frank,2000,corporate
8,Henry,5000,corporate
```

### Step 6: Explain a Decision

This is where ELSPETH shines. Ask "why did Bob's transaction get routed to high_values?"

`--row` takes a Landscape row ID - a 32-character hexadecimal identifier minted
at ingest, not the `id` column from the CSV - so look it up first:

```bash
# Look up the second transaction in the latest run (row_index is zero-based)
ROW_ID=$(sqlite3 examples/threshold_gate/runs/audit.db "SELECT row_id FROM rows WHERE run_id = (SELECT run_id FROM runs ORDER BY started_at DESC LIMIT 1) AND row_index = 1")

# Launch the lineage explorer TUI for that row
elspeth explain --run latest --row "$ROW_ID" --database examples/threshold_gate/runs/audit.db --settings examples/threshold_gate/settings.yaml
```

This launches an interactive terminal UI where you can explore:
- The source row and its content hash
- Each processing step (transforms, gates)
- Branch labels, repeated DAG joins, and routing decisions
- Final destination and artifact hash

Use arrow keys to navigate the tree, Enter to update the detail panel, `r` to
refresh, and `q` to quit.

> **Tip:** Use `--no-tui` for plain text output or `--json` for machine-readable output instead of the interactive TUI. Both take the same `--row "$ROW_ID"` from the query above. Without `--row` the TUI still opens, but it shows only the pipeline structure - no token or outcome for a particular row.

Every decision is traceable. If an auditor asks "why was this transaction flagged?", you have the answer.

---

## Option B: Running in the Web UI

The Web UI is the browser-based authoring and execution surface. It is not a
separate engine: composed pipelines are validated and executed through the same
runtime path as hand-edited YAML, and run evidence is recorded in the configured
audit store.

Use this path when you want to:

- build or revise a pipeline with the Web Composer
- upload source files into a session-scoped file store
- inspect the graph, YAML, validation, audit-readiness, and run outputs in one
  place
- start a background run and watch progress in the browser

> **Note:** The Web Composer requires whatever LLM/provider configuration your
> deployment uses for composition. If you want the fully offline path, use
> [Option A](#option-a-running-locally-python).

### Step 1: Install the Web UI Extra

From the repository root:

```bash
uv sync --frozen --extra webui --extra dev
source .venv/bin/activate
node --version  # must report v24.x
npm --version   # must report 11.x
```

### Step 2: Build the Frontend Bundle

```bash
npm --prefix src/elspeth/web/frontend ci
npm --prefix src/elspeth/web/frontend run build
```

The FastAPI app serves the built React bundle from
`src/elspeth/web/frontend/dist/`.

### Step 3: Create a Local Demo User

Create the required local data roots and generate fresh development-only
signing keys:

```bash
mkdir -p data/blobs data/outputs
export ELSPETH_WEB__SECRET_KEY="$(openssl rand -hex 32)"
export ELSPETH_WEB__SHAREABLE_LINK_SIGNING_KEY="$(openssl rand -base64 32)"
export ELSPETH_WEB__COMPOSER_MAX_COMPOSITION_TURNS=15
export ELSPETH_WEB__COMPOSER_CONTEXT_MAX_PROMPT_TOKENS=200000  # set to your model gateway's prompt-token limit
export ELSPETH_WEB__COMPOSER_MAX_DISCOVERY_TURNS=10
export ELSPETH_WEB__COMPOSER_TIMEOUT_SECONDS=180.0
export ELSPETH_WEB__COMPOSER_RATE_LIMIT_PER_MINUTE=60

elspeth composer users add demo \
  --display-name "Demo User" \
  --email demo@example.com
```

When prompted, enter `demo12345` as the password. Do not reuse these credentials
or signing keys outside local development.

### Step 4: Start the Web App

```bash
elspeth web --host 127.0.0.1 --port 8451
```

Open <http://127.0.0.1:8451> and sign in with `demo` / `demo12345`.

### Step 5: Create a Browser-Authored Version

1. Complete or skip the first-run tutorial, then choose **+ New session** in the session switcher.
2. Open the Composer chat.
3. Upload `examples/threshold_gate/input.csv` through the **Files** panel with
   **Upload**.
4. Tell the composer:

   ```text
   Use the uploaded transactions CSV as the source. Build a pipeline that routes
   rows with amount > 1000 to a high_values CSV output and all other rows to a
   normal CSV output. Send rows the gate cannot route to a gate_errors CSV
   output. Validate it before running.
   ```

5. Review the applied changes, resolve any decision cards and accept or
   reject any pending proposal. If the composer asks for field types, keep the same schema
   as the CLI example: `id: int`, `name: str`, `amount: int`, `category: str`.
6. When validation passes, use **Run pipeline**.

The completion bar also exposes **Share inspect link**. If you want to compare the
browser-authored configuration with `examples/threshold_gate/settings.yaml`,
open **Export YAML** from the command palette (`Ctrl+Shift+Y`).

### Step 6: Inspect the Browser Run

After the run starts, the UI keeps execution in the session:

- progress streams while the run is active
- output artifacts appear in the run results and file surfaces
- diagnostics show validation or runtime failures instead of leaving a silent
  spinner
- audit-readiness and generated YAML stay attached to the composition you ran

The important model is the same as the CLI walkthrough:

```text
source CSV -> threshold decision -> normal/high-value outputs -> audit record
```

---

## Option C: Running with Docker

Select a tag that you have confirmed exists in the registry. Do not use a
moving `latest` tag or infer an image tag from the package version:

```bash
: "${IMAGE_TAG:?export an exact published sha-* or v* image tag}"
docker buildx imagetools inspect \
  "ghcr.io/dta-au/elspeth:${IMAGE_TAG}" >/dev/null
```

### Step 1: Set Up Directory Structure

Create a working directory with the required structure:

```bash
mkdir -p my-pipeline/{config,input,output,data}
cd my-pipeline
# The container writes as UID/GID 1654.
sudo chown 1654:1654 output data
```

### Step 2: Create Input Data

```bash
cat > input/transactions.csv << 'EOF'
id,name,amount,category
1,Alice,500,retail
2,Bob,1500,wholesale
3,Charlie,250,retail
4,Diana,3000,wholesale
5,Eve,750,retail
6,Frank,2000,corporate
7,Grace,100,retail
8,Henry,5000,corporate
EOF
```

### Step 3: Create Pipeline Configuration

```bash
cat > config/pipeline.yaml << 'EOF'
# SENSE: Load from CSV
sources:
  primary:
    plugin: csv
    on_success: gate_in
    options:
      path: /app/input/transactions.csv  # Container path!
      schema:
        mode: fixed
        fields:
          - "id: int"
          - "name: str"
          - "amount: int"
          - "category: str"
      on_validation_failure: discard

# DECIDE: Route high-value transactions
gates:
  - name: amount_threshold
    input: gate_in
    condition: "row['amount'] > 1000"
    routes:
      "true": high_values
      "false": output
    on_error: gate_errors

# ACT: Write to output files
sinks:
  gate_errors:
    plugin: csv
    on_write_failure: discard
    options:
      path: /app/output/gate_errors.csv
      schema: {mode: observed}
  output:
    plugin: csv
    on_write_failure: discard
    options:
      path: /app/output/normal.csv  # Container path!
      schema:
        mode: fixed
        fields:
          - "id: int"
          - "name: str"
          - "amount: int"
          - "category: str"
  high_values:
    plugin: csv
    on_write_failure: discard
    options:
      path: /app/output/high_values.csv  # Container path!
      schema:
        mode: fixed
        fields:
          - "id: int"
          - "name: str"
          - "amount: int"
          - "category: str"

# Audit trail
landscape:
  url: sqlite:////app/data/audit.db  # Note: 4 slashes for absolute path

# Payloads of that database, on the same volume
payload_store:
  base_path: /app/data/payloads
EOF
```

**Important:** Use paths inside the container (`/app/input/...`).

### Step 4: Validate the Configuration

```bash
docker run --rm \
  -v $(pwd)/config:/app/config:ro \
  -v $(pwd)/input:/app/input:ro \
  ghcr.io/dta-au/elspeth:${IMAGE_TAG} \
  validate --settings /app/config/pipeline.yaml
```

**Expected output:**

```
✅ Pipeline configuration valid!
  Sources: primary=csv
  Transforms: 0
  Aggregations: 0
  Sinks: gate_errors, output, high_values
  Graph: 5 nodes, 4 edges
```

### Step 5: Run the Pipeline

```bash
docker run --rm \
  -v $(pwd)/config:/app/config:ro \
  -v $(pwd)/input:/app/input:ro \
  -v $(pwd)/output:/app/output \
  -v $(pwd)/data:/app/data \
  ghcr.io/dta-au/elspeth:${IMAGE_TAG} \
  run --settings /app/config/pipeline.yaml --execute
```

**Expected output:**

```
[DATABASE] Connecting...
Rate limits: 200/min default, no wait cap; 0 services configured
[DATABASE] ✓ Completed in 0.18s
[GRAPH] Building...
[GRAPH] ✓ Completed in 0.00s
[SOURCE] Initializing → csv...
[SOURCE] ✓ Completed in 0.00s
[PROCESS] Processing...
  Processing: 8 rows | 20 rows/sec | ✓8 ✗0 ⚠0 ↪8 ↯0
[PROCESS] ✓ Completed in 0.41s

✓ Run COMPLETED: 8 rows processed | ✓8 succeeded | ✗0 failed | ⚠0 quarantined | →8 routed (output:4, high_values:4) | 0.43s total
```

Timings, the number of `Processing:` progress lines, and the order of the sinks
in the routed summary vary between runs.

### Step 6: Check the Results

```bash
# Normal transactions
cat output/normal.csv

# High-value transactions
cat output/high_values.csv
```

### Step 7: Explain a Decision

`--row` takes a Landscape row ID, not the `id` column from the CSV. Look up
the second transaction in the latest run with SQLite in the container:

```bash
ROW_ID=$(docker run --rm --entrypoint python -v "$(pwd)/data:/app/data:ro" \
  ghcr.io/dta-au/elspeth:${IMAGE_TAG} -c '
import sqlite3
db = sqlite3.connect("file:/app/data/audit.db?mode=ro", uri=True)
print(db.execute("SELECT row_id FROM rows WHERE run_id = (SELECT run_id FROM runs ORDER BY started_at DESC LIMIT 1) AND source_row_index = 1").fetchone()[0])')
```

For Docker environments where the TUI is unavailable, use non-interactive output:

```bash
docker run --rm \
  -v $(pwd)/data:/app/data:ro \
  ghcr.io/dta-au/elspeth:${IMAGE_TAG} \
  explain --run latest --row "$ROW_ID" --no-tui --database /app/data/audit.db
```

`--no-tui` and `--json` both require either `--row` or `--token`.

> **Tip:** Use `--no-tui` for plain text output or `--json` for machine-readable output. The TUI requires an interactive terminal, so use these flags in CI/CD environments.

---

## Using docker-compose

For repeated runs, docker-compose is more convenient:

```yaml
# docker-compose.yaml
services:
  elspeth:
    image: ghcr.io/dta-au/elspeth:${IMAGE_TAG:?set the confirmed published tag}
    volumes:
      - ./config:/app/config:ro
      - ./input:/app/input:ro
      - ./output:/app/output
      - ./data:/app/data
```

```bash
# Validate
docker compose run --rm elspeth validate --settings /app/config/pipeline.yaml

# Run
docker compose run --rm elspeth run --settings /app/config/pipeline.yaml --execute

# Explain (interactive TUI)
ROW_ID=$(docker compose run --rm -T --entrypoint python elspeth -c '
import sqlite3
db = sqlite3.connect("file:/app/data/audit.db?mode=ro", uri=True)
print(db.execute("SELECT row_id FROM rows WHERE run_id = (SELECT run_id FROM runs ORDER BY started_at DESC LIMIT 1) AND source_row_index = 1").fetchone()[0])')
docker compose run --rm elspeth explain --run latest --row "$ROW_ID" --database /app/data/audit.db
```

---

## What Just Happened?

Let's trace through the pipeline:

### 1. SENSE (Source)

The CSV source:
- Loaded 8 rows from `input.csv`
- Validated each row against the schema (`id: int`, `amount: int`)
- Coerced string values to integers (CSV stores everything as strings)
- Would have recorded and discarded invalid rows (`on_validation_failure: discard`)

### 2. DECIDE (Gate)

The threshold gate:
- Received rows on its `gate_in` input connection
- Evaluated `row['amount'] > 1000` for each row
- Rows with `true` → routed to `high_values` sink
- Rows with `false` → routed to `output` sink

### 3. ACT (Sinks)

Three CSV sinks:
- `output` → wrote 4 normal transactions
- `high_values` → wrote 4 high-value transactions
- `gate_errors` → received no rows

Each output file has a content hash in the audit trail.

### 4. AUDIT (Landscape)

The audit database recorded:
- Run configuration (so you can see exactly what settings were used)
- Every row's journey through the pipeline
- Every gate evaluation with the condition result
- Content hashes of all output files

---

## Try These Modifications

### Change the Threshold

Edit the gate condition:

```yaml
gates:
  - name: amount_threshold
    input: gate_in
    condition: "row['amount'] > 500"  # Lower threshold
    routes: {"true": high_values, "false": output}
    on_error: gate_errors
```

Re-run and see how the routing changes.

In the Web UI, ask the composer to change the threshold and then review the
updated validation result before using **Run pipeline** again.

### Add a Third Tier

Route "premium" transactions (> $2500) separately:

```yaml
sources:
  primary:
    plugin: csv
    on_success: premium_check_in
    options: ...

gates:
  - name: premium_check
    input: premium_check_in
    condition: "row['amount'] > 2500"
    routes:
      "true": premium
      "false": high_value_check_in    # Chain to next gate
    on_error: gate_errors

  - name: high_value_check
    input: high_value_check_in
    condition: "row['amount'] > 1000"
    routes:
      "true": high_values
      "false": output
    on_error: gate_errors

sinks:
  gate_errors:
    # ... keep the error sink from the walkthrough
  output:
    # ... normal transactions
  high_values:
    # ... high-value transactions
  premium:
    plugin: csv
    on_write_failure: discard
    options:
      path: /app/output/premium.csv
      schema:
        mode: observed
```

### Add a Transform

Add a computed field before routing. Computing a value is `value_transform`'s
job: an ordered list of `operations`, each with a `target` field and an
`expression` in the restricted expression language. (`field_mapper` is the
rename/select transform — it cannot compute new values.)

```yaml
sources:
  primary:
    plugin: csv
    on_success: tier_in
    options: ...

transforms:
  - name: add_tier
    plugin: value_transform
    input: tier_in
    on_success: tier_gate_in
    on_error: discard
    options:
      schema:
        mode: observed
      operations:
        - target: tier
          expression: "row['amount'] > 2500 and 'premium' or (row['amount'] > 1000 and 'high' or 'normal')"

gates:
  - name: tier_router
    input: tier_gate_in
    condition: "row['tier'] == 'premium'"
    routes:
      "true": premium
      "false": output
    on_error: gate_errors
```

The `output` sink from the walkthrough declares `mode: fixed` with exactly four
fields, so it rejects the new `tier` field and the pipeline fails to build with
a schema contract violation on the `tier_router` -> `output` edge. Add
`- "tier: str"` to that sink's `schema.fields`, or relax it to `mode: flexible`
without declaring `tier`, or insert a `field_mapper` with `select_only: true`
ahead of it. The `premium` sink needs no change - it is `mode: observed`.

---

## Troubleshooting

For comprehensive troubleshooting, see the [Troubleshooting Guide](troubleshooting.md). Quick fixes for common issues:

### Docker-Specific Issues

- **"File not found"** - See [File Not Found Errors](troubleshooting.md#file-not-found-errors)
- **"Permission denied"** - See [Permission Denied on Output](troubleshooting.md#permission-denied-on-output)

### "Invalid schema" error

**Symptom:** `ValidationError: field 'amount' expected int, got str`

**Fix:** Add type coercion in schema:
```yaml
schema:
  mode: fixed
  fields:
    - "amount: int"  # Will coerce "1500" to 1500
```

### Nothing in high_values.csv

**Symptom:** All rows go to normal.csv

**Fix:** Ensure the source schema coerces numeric fields. The expression parser does NOT allow function calls like `int()`:
```yaml
# In source config - coerce to int at source
sources:
  primary:
    plugin: csv
    on_success: gate_in
    options:
      schema:
        mode: fixed
        fields:
          - "amount: int"  # Coerces "1500" to 1500

# Then in gate condition - amount is already an int
condition: "row['amount'] > 1000"
```

---

## Next Steps

Now that you've built your first pipeline:

1. **Add an LLM transform** - See `examples/openrouter_sentiment/` for LLM classification
2. **Try browser authoring** - See [User Manual: Web Composer](user-manual.md#web-composer)
3. **Share a browser-authored pipeline for review** - See [Sharing Pipelines](sharing-pipelines.md)
4. **Export the audit trail** - Add `landscape.export` to create signed exports
5. **Build a custom plugin** - See [PLUGIN.md](../../PLUGIN.md) for plugin development
6. **Explore the architecture** - See [ARCHITECTURE.md](../../ARCHITECTURE.md) for system design

---

## Quick Reference

### Local Commands

```bash
elspeth validate --settings path/to/settings.yaml
elspeth run --settings path/to/settings.yaml --execute
elspeth explain --run latest --row "$ROW_ID" --database examples/threshold_gate/runs/audit.db
elspeth plugins list
elspeth plugins list --format json
elspeth plugins inspect source csv
```

### Web UI Commands

```bash
uv sync --frozen --extra webui --extra dev
source .venv/bin/activate

npm --prefix src/elspeth/web/frontend ci
npm --prefix src/elspeth/web/frontend run build

mkdir -p data/blobs data/outputs
export ELSPETH_WEB__SECRET_KEY="$(openssl rand -hex 32)"
export ELSPETH_WEB__SHAREABLE_LINK_SIGNING_KEY="$(openssl rand -base64 32)"
export ELSPETH_WEB__COMPOSER_MAX_COMPOSITION_TURNS=15
export ELSPETH_WEB__COMPOSER_CONTEXT_MAX_PROMPT_TOKENS=200000  # set to your model gateway's prompt-token limit
export ELSPETH_WEB__COMPOSER_MAX_DISCOVERY_TURNS=10
export ELSPETH_WEB__COMPOSER_TIMEOUT_SECONDS=180.0
export ELSPETH_WEB__COMPOSER_RATE_LIMIT_PER_MINUTE=60
elspeth web --host 127.0.0.1 --port 8451
```

| UI Control | Description |
|------------|-------------|
| `+ New session` | Start a new browser composition session |
| `Upload` | Add a session-scoped source file |
| `Run pipeline` | Execute the validated composition |
| `Export YAML` | Inspect or download generated YAML |
| `Share inspect link` | Create a review link after validation, completion and readiness checks pass |

### Docker Commands

```bash
docker run --rm \
  -v $(pwd)/config:/app/config:ro \
  -v $(pwd)/input:/app/input:ro \
  -v $(pwd)/output:/app/output \
  -v $(pwd)/data:/app/data \
  ghcr.io/dta-au/elspeth:${IMAGE_TAG:?set the confirmed published tag} \
  <command>
```

| Command | Description |
|---------|-------------|
| `validate --settings /app/config/pipeline.yaml` | Check configuration |
| `run --settings /app/config/pipeline.yaml --execute` | Run pipeline |
| `explain --run latest --row <row_id> --database <path>` | Explain decision (TUI) |
| `plugins list` | List available plugins |
| `plugins list --format json` | Emit plugin catalog JSON |
| `plugins inspect <type> <name>` | Inspect one plugin schema |
| `--help` | Show all commands |

---

## See Also

- [README.md](../../README.md) - Project overview
- [User Manual](user-manual.md) - CLI and Web Composer reference
- [Sharing Pipelines](sharing-pipelines.md) - Save-for-review and shared inspect flow
- [Docker Guide](docker.md) - Complete Docker deployment
- [PLUGIN.md](../../PLUGIN.md) - Creating custom plugins
- [examples/](../../examples/) - More example pipelines
