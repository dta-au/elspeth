---
name: tier-model-deep-dive
description: >
  Detailed trust tier examples and rules for writing plugins — external call boundaries
  in transforms, pipeline template error handling, coercion rules by plugin type, and
  operation wrapping rules. Use when writing or modifying sources, transforms, sinks,
  or any plugin code that handles data at trust boundaries.
---

# Three-Tier Trust Model — Deep Reference

This skill provides detailed code examples, tables, and boundary rules for ELSPETH's
three-tier trust model. For the core rules (what each tier means), see CLAUDE.md.

## External Call Boundaries in Transforms

**CRITICAL:** Trust tiers are about **data flows**, not plugin types. **Any data crossing from an external system is Tier 3**, regardless of which plugin makes the call.

Transforms that make external calls (LLM APIs, HTTP requests, database queries) create **mini Tier 3 boundaries** within their implementation:

```python
def process(self, row: PipelineRow, ctx: PluginContext) -> TransformResult:
    # row enters as Tier 2 (pipeline data - trust the schema)

    # The client checks declared refusals and filters first. Both are terminal.
    llm_response = self._llm_client.chat_completion(model=model, messages=messages)

    # Validate Tier 3 replies immediately. The retry loop bounds requests
    # by retry.max_attempts and records rejected_attempts on the row outcome,
    # including eventual success. Malformation warrants no capacity backoff.
    try:
        parsed = json.loads(llm_response.content)
    except json.JSONDecodeError:
        raise MalformedGenerationError("json_parse_failed", call_id=llm_response.call_id) from None
    if not isinstance(parsed, dict):
        raise MalformedGenerationError("invalid_json_type", call_id=llm_response.call_id)
    if "category" not in parsed:
        raise MalformedGenerationError("missing_output_field", call_id=llm_response.call_id)
    if not isinstance(parsed["category"], str):
        raise MalformedGenerationError("field_type_mismatch", call_id=llm_response.call_id)

    # 3. NOW it's our data (Tier 2) — validated, trust it
    output = {**row.to_dict(), "llm_classification": parsed["category"]}
    contract = propagate_contract(input_contract=row.contract, output_row=output, transform_adds_fields=True)
    return TransformResult.success(PipelineRow(output, contract), success_reason={"action": "llm_classified"})
```

**The rule: Minimize the distance external data travels before you validate it.**

- Validate immediately — right after the external call returns
- Coerce once — normalize types at the boundary
- Trust thereafter — once validated, it's Tier 2 pipeline data
- Don't carry raw external data — passing `llm_response` to helper methods without validation
- Don't defer validation — "I'll check it later when I use it"
- Don't validate multiple times — if it's validated once, trust it

**Common external boundaries in transforms:**

| External Call Type | Tier 3 Boundary | Validation Pattern |
|-------------------|-----------------|-------------------|
| LLM API response | Response content | Wrap JSON parse, validate type is dict, check required fields |
| HTTP API response | Response body | Wrap request, validate status code, parse and validate schema |
| Database query results | Result rows | Validate row structure, handle missing fields, coerce types |
| File reads (in transform) | File contents | Same validation as source plugins |
| Message queue consume | Message payload | Parse format, validate schema, quarantine malformed messages |

## Coercion Rules by Plugin Type

| Plugin Type | Coercion Allowed? | Rationale |
|-------------|-------------------|-----------|
| **Source** | Yes | Normalizes external data at ingestion boundary |
| **Transform (on row)** | No | Wrong types can be row data. Rejected by a RETURNED `TransformResult.error(...)` routed via `on_error`, never raised |
| **Transform (on external call)** | Yes | External response is Tier 3 - validate/coerce immediately |
| **Sink** | No | Wrongly typed values follow `on_write_failure` |

**Wrongly-typed row value at a transform.** Under an `observed` schema (or a
field typed `any`) the type is row data. Do not coerce it and do not raise on
it: a bare `TypeError` escaping `process()` matches no engine conversion and
aborts the run. Return `TransformResult.error({...}, retryable=False)` naming
the field, the expected and found type and the row index, never the value. At
a batch node (aggregation or collector) one such row fails the WHOLE batch;
the aggregation's `on_error` routes every buffered row. A batch helper that
returns a value raises `BatchRowTypeError` (`plugins/transforms/_batch_row_types.py`)
and `process()` converts it once. `tests/unit/plugins/test_process_path_type_error_gate.py`
refuses an explicit `raise TypeError` that a class's own `process` reaches through
its methods, same-module bases and module functions; it does not follow composed
helper objects or code in another module, so a green gate does not prove the
transform cannot abort.

## Operation Wrapping Rules

| What You're Accessing | Wrap in try/except? | Why |
|----------------------|---------------------|-----|
| `self._config.field` | No | Our code, our config - crash on bug |
| `self._internal_state` | No | Our code - crash on bug |
| `queries.get_node_states_for_token(token_id)` | No | Our data - crash on corruption |
| `checkpoint.sequence_number` | No | Our data - we wrote this record |
| `row["field"]` arithmetic/parsing | Yes | Their data values can fail operations |
| `external_api.call(row["id"])` | Yes | External system, anything can happen |
| `json.loads(external_response)` | Yes | External data - validate immediately |
| `validated_dict["field"]` | No | Already validated at boundary - trust it |

**Rule of thumb:**

- **Reading from Landscape tables?** Crash on any anomaly - it's our data.
- **Reading checkpoints or deserialized audit JSON?** Crash on any anomaly - it's our data.
- **Operating on row field values?** Wrap operations, return an error result and route via `on_error`.
- **Calling external systems?** Wrap call AND validate response immediately at boundary.
- **Using already-validated external data?** Trust it - no defensive `.get()` needed.
- **Accessing internal state?** Let it crash - that's a bug to fix.

**Serialization does not change trust tier.** Data we wrote to our own database or checkpoint file is still Tier 1 when we read it back, even though it passes through `json.loads()` or SQLAlchemy deserialization. The trust boundary is about *who authored the data*, not the transport format. Checkpoints, audit records, and Landscape tables are all our data — we defined the schema, we wrote the values, we own the invariants. If a deserialized checkpoint is missing a `checkpoint_id` or `sequence_number`, that is corruption in our system, not a data quality issue to handle gracefully. Crash immediately.

## Pipeline Templates as Tier 2 Data

Pipeline templates (Jinja2 prompt templates in YAML config) are **Tier 2 — user-provided, validated at load time, trusted during rendering**. This creates two distinct error categories:

| Failure Type | When | Effect | Example |
|-------------|------|--------|---------|
| **Structural** (parse) | Init time | Stop run — no row will ever succeed | `{% if unclosed` (syntax error) |
| **Operational** (render) | Per-row | Route via `on_error`, continue pipeline | `{{ row.missing_field }}` (undefined variable) |

**Rules:**

- Templates are parsed at plugin construction (`__init__` / `__post_init__`); the render worker compiles the source again for each request
- `TemplateSyntaxError` during parse -> `TemplateError` propagates up -> run fails at setup
- `UndefinedError` / `SecurityError` during render -> `TemplateError` caught by transform -> `TransformResult.error()` -> row follows `on_error`
- Per-query template overrides (multi-query LLM transforms) are pre-compiled in `MultiQueryStrategy.__post_init__`, not deferred to first row

**Why this matters:** A broken template can never produce valid results for any row. Deferring the parse error to render time would misclassify a config error (structural) as a data error (operational), rejecting the first row instead of stopping the run.

## Tier 2 Nuance: Type-Safe != Operation-Safe

```python
# Data is type-valid (int), but operation fails
row = {"divisor": 0}  # Passed source validation
result = 100 / row["divisor"]  # ZeroDivisionError - wrap this!

# Data is type-valid (str), but content is problematic
row = {"date": "not-a-date"}  # Passed as str
parsed = datetime.fromisoformat(row["date"])  # ValueError - wrap this!
```
