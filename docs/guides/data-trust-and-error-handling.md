# Data Trust Model & Error Handling Guide

**MANDATORY READING** when working on: Sources, Transforms, Sinks, Aggregations, external API integrations, Landscape recording, or any code that handles data crossing system boundaries. (Gates are config-driven operations, not plugins — see [Gate Settings](../reference/configuration.md#gate-settings).)

## Overview

ELSPETH's error handling philosophy is built on a fundamental insight: **different data has different trust levels**, and the correct error response depends entirely on whose data failed.

This guide covers:
1. The Three-Tier Trust Model
2. Plugin Ownership implications
3. The Defensive Programming Prohibition
4. Decision frameworks for error handling

## The Three-Tier Trust Model

ELSPETH has three fundamentally different trust tiers with distinct handling rules:

### Tier 1: Our Data (Audit Database / Landscape) - FULL TRUST

**Must be 100% pristine at all times.** We wrote it, we own it, we trust it completely.

- Bad data in the audit trail = **crash immediately**
- No coercion, no defaults, no silent recovery
- If we read garbage from our own database, something catastrophic happened (bug in our code, database corruption, tampering)
- Every field must be exactly what we expect - wrong type = crash, NULL where unexpected = crash, invalid enum value = crash

**Why this matters for audit integrity:**

The audit trail must show what happened. If ELSPETH turned a damaged value into one that looked valid, an auditor asking “Why was row 42 routed here?” could get the wrong answer without any sign of the fault. ELSPETH stops when it detects damaged audit data.

**Examples of Tier 1 data:**
- `landscape.query.get_node_states_for_token(token_id)` results
- `node_states` table records
- `calls` table records
- Run configuration stored in `runs` table
- Any data read from the audit database

**Correct handling:**
```python
# CORRECT - Let it crash if our data is corrupt
node_states = landscape.query.get_node_states_for_token(token_id)
node_id = node_states[0].node_id  # Direct access - crash if missing

# WRONG - Defensive handling on our own data
node_states = landscape.query.get_node_states_for_token(token_id)
node_id = getattr(node_states[0], 'node_id', None)  # NO! Hides corruption
if node_id is None:
    node_id = "unknown"  # Wrong: records a value that was never there
```

### Tier 2: Pipeline Data (Post-Source) - ELEVATED TRUST ("Probably OK")

**Type-valid but potentially operation-unsafe.** Data that passed source validation.

- Types are trustworthy (source validated and/or coerced them)
- Values might still cause operation failures (division by zero, invalid date formats, etc.)
- Transforms/sinks **expect conformance** and check it: a value of the wrong type costs its row, whoever promised the type (see the last point)
- **No coercion** at transform/sink level - if a transform receives `"42"` when it expected `int`, the row is rejected and the value is not converted. If a plugin upstream promised an `int`, fix that plugin
- Types are only as trustworthy as the schema that checked them. A field a fixed schema declares was type-checked at the source; a field an `observed` schema, or a schema that leaves the field untyped, carries was not, so its type is row data. Either way the row is **rejected, not coerced and not raised on**: a transform returns `TransformResult.error(...)` and the row leaves through its `on_error`; at a batch node (aggregation or collector) one such row fails the WHOLE batch; at a sink the row goes the sink's `on_write_failure` way. The reason names the field, the expected and found type and the row index, never the value. A raised `TypeError` does not reject a row: nothing in the engine converts it, so it aborts the run

**Not yet met in 0.8.22.** If rows reach one step with different types
for the same field, the run can stop. Two sources can disagree on a
field's type. In `blob_csv_expand`, one row can supply a CSV column named
`count` as text while another carries an integer field named `count`.

**Why plugins don't coerce:**

Plugins have contractual obligations. If a transform's `output_schema` says `int` and it outputs `str`, that's a bug we fix by fixing the plugin, not by coercing downstream. Coercing downstream would:
1. Hide the upstream bug
2. Make debugging impossible ("where did this become a string?")
3. Potentially produce wrong results silently

**Critical nuance: Type-safe doesn't mean operation-safe:**

```python
# Data is type-valid (int), but operation fails
row = {"divisor": 0}  # Passed source validation ✓
result = 100 / row["divisor"]  # 💥 ZeroDivisionError - wrap this!

# Data is type-valid (str), but content is problematic
row = {"date": "not-a-date"}  # Passed as str ✓
parsed = datetime.fromisoformat(row["date"])  # 💥 ValueError - wrap this!

# Data is type-valid (list), but might be empty
row = {"items": []}  # Passed source validation ✓
first = row["items"][0]  # 💥 IndexError - wrap this!
```

**Correct handling:**
```python
def process(self, row: PipelineRow, ctx: TransformContext) -> TransformResult:
    # Wrap operations that can fail on valid-typed but problematic values
    try:
        result = row["numerator"] / row["denominator"]
    except ZeroDivisionError:
        return TransformResult.error({"reason": "invalid_input", "error_type": "division_by_zero", "field": "denominator"})

    output = row.to_dict()
    output["result"] = result
    return TransformResult.success(
        PipelineRow(output, self._align_output_contract(row.contract)),
        success_reason={"action": "transformed", "fields_added": ["result"]},
    )
```

### Tier 3: External Data (Source Input) - ZERO TRUST

**Can be literal trash.** We don't control what external systems feed us.

- Malformed CSV rows, NULLs everywhere, wrong types, unexpected JSON structures
- **Validate at the boundary, coerce where possible, record what we got**
- Sources MAY coerce: `"42"` → `42`, `"true"` → `True` (normalizing external data)
- Quarantine rows that can't be coerced/validated
- The audit trail records "row 42 was quarantined because field X was NULL" - that's a valid audit outcome

**Why user data is different:**

User data is a trust boundary. A CSV with garbage in row 500 shouldn't crash the entire pipeline - we record the problem, quarantine the row, and keep processing the other 10,000 rows. The audit trail documents exactly what happened.

**Examples of Tier 3 data:**
- CSV file contents
- JSON API responses
- Database query results from external databases
- LLM API responses
- HTTP webhook payloads
- Message queue messages
- File contents read by transforms

### The Trust Flow Diagram

```text
EXTERNAL DATA              PIPELINE DATA              AUDIT TRAIL
(zero trust)               (elevated trust)           (full trust)
                           "probably ok"

┌─────────────────┐        ┌─────────────────┐        ┌─────────────────┐
│ External Source │        │ Transform/Sink  │        │ Landscape DB    │
│                 │        │                 │        │                 │
│ • Coerce OK     │───────►│ • No coercion   │───────►│ • Crash on      │
│ • Validate      │ types  │ • Expect types  │ record │   any anomaly   │
│ • Quarantine    │ valid  │ • Wrap ops on   │ what   │ • No coercion   │
│   failures      │        │   row values    │ we     │   ever          │
│                 │        │ • Bug if types  │ saw    │                 │
│                 │        │   are wrong     │        │                 │
└─────────────────┘        └─────────────────┘        └─────────────────┘
         │                          │
         │                          │
    Source is the              Operations on row
    ONLY place coercion        values need wrapping
    is allowed                 (values can still fail)
```

## External Call Boundaries in Transforms

**CRITICAL:** Trust tiers are about **data flows**, not plugin types. **Any data crossing from an external system is Tier 3**, regardless of which plugin makes the call.

Transforms that make external calls (LLM APIs, HTTP requests, database queries) create **mini Tier 3 boundaries** within their implementation. The transform receives Tier 2 data (the row), but the external response is Tier 3.

### The Pattern for External Calls

```python
def process(self, row: PipelineRow, ctx: TransformContext) -> TransformResult:
    # row enters as Tier 2 (pipeline data - trust the schema)
    customer_id = row["customer_id"]  # Direct access OK - it's Tier 2

    # The client checks for a declared refusal or filter before parsing.
    llm_response = self._llm_client.query(prompt)
    call_id = llm_response.call_id
    try:
        parsed = json.loads(llm_response.content)
    except json.JSONDecodeError:
        raise MalformedGenerationError("json_parse_failed", call_id=call_id) from None
    if not isinstance(parsed, dict):
        raise MalformedGenerationError("invalid_json_type", call_id=call_id)
    if "category" not in parsed:
        raise MalformedGenerationError("missing_output_field", call_id=call_id)
    if not isinstance(parsed["category"], str):
        raise MalformedGenerationError("field_type_mismatch", call_id=call_id)

    # NOW it's our data (Tier 2) - add to row and continue
    output = row.to_dict()
    output["llm_classification"] = parsed["category"]  # Safe - validated above
    return TransformResult.success(
        PipelineRow(output, self._align_output_contract(row.contract)),
        success_reason={"action": "classified", "fields_added": ["llm_classification"]},
    )
```

### The Rule: Minimize Distance Before Validation

- ✅ **Validate immediately** - right after the external call returns
- ✅ **Coerce once** - normalize types at the boundary
- ✅ **Trust thereafter** - once validated, it's Tier 2 pipeline data
- ❌ **Don't carry raw external data** - passing `llm_response` to helper methods without validation
- ❌ **Don't defer validation** - "I'll check it later when I use it"
- ❌ **Don't validate multiple times** - if it's validated once, trust it

### Common External Boundaries in Transforms

| External Call Type | Tier 3 Boundary | Validation Pattern |
|-------------------|-----------------|-------------------|
| LLM API response | Response content | Wrap JSON parse, validate type is dict, check required fields |
| HTTP API response | Response body | Wrap request, validate status code, parse and validate schema |
| Database query results | Result rows | Validate row structure, handle missing fields, coerce types |
| File reads (in transform) | File contents | Same validation as source plugins |
| Message queue consume | Message payload | Parse format, validate schema, quarantine malformed messages |

### Real Example from LLMTransform (Multi-Query Strategy)

An LLM reply crosses a Tier 3 boundary. A declared refusal or content filter ends
the query even if the provider supplies text. An unknown finish reason also stops
the query. A `length` finish warrants another request only when the query declares
`output_fields`, including when the reply is empty. Unexplained empty content,
unexpected tool calls and malformed provider envelopes warrant another request.

Both transform strategies use `extract_structured_fields` in
`src/elspeth/plugins/transforms/llm/validation.py`. It rejects invalid JSON,
non-object values, missing fields and field type mismatches immediately.
The caller decides how to act on that verdict. The LLM source retains its own
validation policy. Here is the multi-query transform's decision in simplified form.

```python
content = strip_markdown_fences(result.content)
extracted, error = extract_structured_fields(content, spec.output_fields)
if error is not None:
    error["query_name"] = spec.name
    error["query_index"] = query_idx
    raise MalformedGenerationError(error["reason"], details=error, call_id=result.call_id)

# Only validated values enter the row as Tier 2 data.
for suffix, value in extracted.items():
    partial[spec.structured_field_name(suffix)] = value
```

The processor retries a single query. Sequential and pooled multi-query loops
repeat just the affected query and retain completed siblings. Each query has at
most `retry.max_attempts` attempts for malformed replies, including the first.
The existing time limit can stop retries sooner. A malformed reply causes no
capacity backoff. Prose alone does not establish a refusal. If it fails the
declared contract, the same limits apply.

The row records each rejected attempt as `{"call_id": "...", "reason": "..."}`
in `success_reason.metadata.rejected_attempts` on recovery or
`reason.rejected_attempts` on failure. Exhaustion names the contract failure
and the attempt count. A failed multi-query row discards sibling outputs.
The recorded call remains intact.

## Coercion Rules by Plugin Type

| Plugin Type | Coercion Allowed? | Rationale |
|-------------|-------------------|-----------|
| **Source** | ✅ Yes | Normalizes external data at ingestion boundary |
| **Transform (on row data)** | ❌ No | Receives validated data; wrong types = upstream bug. Rejected by a RETURNED `TransformResult.error(...)`; the row routes via `on_error`. Never raised |
| **Transform (on external call response)** | ✅ Yes | External response is Tier 3 - validate/coerce immediately |
| **Sink** | ❌ No | A row that does not fit the sink's schema is refused, not converted; it goes the sink's `on_write_failure` way and the run goes on |
| **Gate** | ❌ No | Every gate requires `on_error` (sink name or `discard`). If the condition fails or returns no matching route, only that row goes there. |
| **Aggregation** | ❌ No | Receives validated data. A wrongly-typed row is rejected by a RETURNED error, which fails the WHOLE batch: every buffered row routes via the aggregation's `on_error` (a sink, or `discard`). Never raised |

## Operation Wrapping Rules

| What You're Accessing | Wrap in try/except? | Why |
|----------------------|---------------------|-----|
| `self._config.field` | ❌ No | Our code, our config - crash on bug |
| `self._internal_state` | ❌ No | Our code - crash on bug |
| `landscape.query.get_node_states_for_token(token_id)` | ❌ No | Our data - crash on corruption |
| `row["field"]` arithmetic/parsing | ✅ Yes | Their data values can fail operations |
| `external_api.call(row["id"])` | ✅ Yes | External system, anything can happen |
| `json.loads(external_response)` | ✅ Yes | External data - validate immediately |
| `validated_dict["field"]` | ❌ No | Already validated at boundary - trust it |

**Rule of thumb:**

- **Reading from Landscape tables?** Crash on any anomaly - it's our data.
- **Operating on row field values?** Wrap operations, return error result, quarantine row.
- **Calling external systems?** Wrap call AND validate response immediately at boundary.
- **Using already-validated external data?** Trust it - no defensive `.get()` needed.
- **Accessing internal state?** Let it crash - that's a bug to fix.

## Plugin Ownership: System Code, Not User Code

**CRITICAL DISTINCTION:** All plugins (Sources, Transforms, Aggregations, Sinks) are **system-owned code**, not user-provided extensions. Gates are config-driven operations, not plugins.

### What This Means

```text
┌─────────────────────────────────────────────────────────────────┐
│                     SYSTEM-OWNED (Full Trust)                    │
│                                                                  │
│  ┌──────────────┐  ┌──────────────┐  ┌──────────────┐           │
│  │   Sources    │  │  Transforms  │  │    Sinks     │           │
│  │  (CSVSource, │  │ (FieldMapper,│  │  (CSVSink,   │           │
│  │  JSONSource) │  │  LLMTransform)│  │ DatabaseSink)│           │
│  └──────────────┘  └──────────────┘  └──────────────┘           │
│                                                                  │
│  ┌──────────────┐  ┌──────────────┐  ┌──────────────┐           │
│  │    Engine    │  │  Landscape   │  │   Contracts  │           │
│  └──────────────┘  └──────────────┘  └──────────────┘           │
└─────────────────────────────────────────────────────────────────┘
                              │
                              │ processes
                              ▼
┌─────────────────────────────────────────────────────────────────┐
│                     USER-OWNED (Zero Trust)                      │
│                                                                  │
│  ┌──────────────────────────────────────────────────────────┐   │
│  │                      USER DATA                            │   │
│  │   CSV files, API responses, database rows, LLM outputs    │   │
│  └──────────────────────────────────────────────────────────┘   │
└─────────────────────────────────────────────────────────────────┘
```

### Implications for Error Handling

| Scenario | Correct Response | WRONG Response |
|----------|------------------|----------------|
| Plugin method throws an unexpected exception | **CRASH** - bug in our code | Catch and log silently |
| Plugin returns wrong type | **ROUTE the row as a `PluginContractViolation`** (Tier 2), recording the bug as evidence with the field, both type names, who declared the type (`declared_by`: the operator's schema, the plugin itself, or upstream) and whether the transform created the field or rewrote an input field (`authorship`) ([ADR-050](../architecture/adr/050-transform-outputs-declare-sources-infer-and-lock.md)); a plugin that emits a field it never declared is Tier 1 and **CRASHES** | Coerce to expected type |
| Plugin missing expected attribute | **CRASH** - interface violation | Use `getattr(x, 'attr', default)` |
| User data has wrong type | Quarantine row, continue | Crash the pipeline |
| User data missing field | Quarantine row, continue | Crash the pipeline |

### Why This Matters for Audit Integrity

A defective plugin that silently produces wrong results is **worse than a crash**:

1. **Crash:** Pipeline stops, operator investigates, bug gets fixed
2. **Silent wrong result:** Data flows through, gets recorded as "correct," auditors see garbage, trust is destroyed

**Example of the problem:**

```python
# WRONG - hides plugin bugs, destroys audit integrity
try:
    result = transform.process(row, ctx)
except Exception:
    result = row  # "just pass through on error"
    logger.warning("Transform failed, using original row")

# RIGHT - plugin bugs crash immediately
result = transform.process(row, ctx)  # Let it crash
```

A bug in `transform.process()` must be visible. Passing the original row through silently would record it as processed even though the transform failed.

### NOT a Plugin Marketplace

ELSPETH uses `pluggy` for clean architecture (hooks, extensibility), NOT to accept arbitrary user plugins:

- Plugins are developed, tested, and deployed as part of ELSPETH
- Plugin code is reviewed with the same rigor as engine code
- Plugin bugs are system bugs - they get fixed in the codebase
- Users configure which plugins to use, they don't write their own

If a future version supports user-authored plugins, those would be sandboxed and treated as untrusted - but that's not the current architecture.

## The Defensive Programming Prohibition

### The Core Rule

This codebase prohibits defensive patterns that mask bugs instead of fixing them. Do not use `.get()`, `getattr()`, `hasattr()`, `isinstance()`, or silent exception handling to suppress errors from:
- Nonexistent attributes
- Malformed data from our own code
- Incorrect types in our own data structures

### The Common Anti-Pattern

A common anti-pattern is when an LLM hallucinates a variable or field name, the code fails, and the "fix" is wrapping it in `getattr(obj, "hallucinated_field", None)` to silence the error. This hides the real bug.

```python
# The bug: LLM hallucinated "user_name" but the field is "username"
user = get_user(id)
name = user.user_name  # AttributeError!

# WRONG "fix" - hides the bug
name = getattr(user, "user_name", "Unknown")  # Silently returns "Unknown"

# RIGHT fix - correct the field name
name = user.username  # Use the actual field
```

### When Code Fails, Fix the Actual Cause

- Correct the field name
- Migrate the data source to emit proper types
- Fix the broken integration
- Update the schema
- Fix the upstream plugin

Typed dataclasses with discriminator fields serve as contracts; access fields directly (`obj.field`) not defensively (`obj.get("field")`). If code would fail without a defensive pattern, that failure is a bug to fix, not a symptom to suppress.

### Legitimate Uses of Defensive Patterns

This prohibition does not extend to genuine use cases where defensive handling is necessary:

#### 1. Operations on Row Values (Their Data)

Even type-valid row data can cause operation failures. Wrap these operations:

```python
# CORRECT - wrapping operations on their data
def process(self, row: PipelineRow, ctx: TransformContext) -> TransformResult:
    try:
        result = row["numerator"] / row["denominator"]  # Their data can be 0
    except ZeroDivisionError:
        return TransformResult.error({"reason": "invalid_input", "error_type": "division_by_zero", "field": "denominator"})
    output = row.to_dict()
    output["result"] = result
    return TransformResult.success(
        PipelineRow(output, self._align_output_contract(row.contract)),
        success_reason={"action": "transformed", "fields_added": ["result"]},
    )

# WRONG - wrapping access to OUR internal state
def process(self, row: PipelineRow, ctx: TransformContext) -> TransformResult:
    try:
        batch_avg = self._total / self._batch_count  # OUR bug if _batch_count is 0
    except ZeroDivisionError:
        batch_avg = 0  # NO! This hides our initialization bug
```

**The distinction:** Wrapping `row["x"] / row["y"]` is correct because `row` is their data. Wrapping `self._x / self._y` is wrong because `self` is our code.

#### 2. External System Boundaries

- **External API responses**: Validating JSON structure from LLM providers or HTTP endpoints before processing
- **Source plugin input**: Coercing/validating external data at ingestion (see Tier 3 above)

Use the [audited client](../contracts/plugin-protocol.md) for the request.
After decoding the reply, check its structure before reading the result:

```python
if not isinstance(data, dict) or "result" not in data:
    return TransformResult.error({"reason": "malformed_response"})
```

#### 3. Framework Boundaries

- **Plugin schema contracts**: Type checking at plugin boundaries where external code meets the framework
- **Configuration validation**: Pydantic validators rejecting malformed config at load time

#### 4. Serialization

- **Pandas dtype normalization**: Converting `numpy.int64` → `int` in canonicalization
- **Serialization polymorphism**: Handling `datetime`, `Decimal`, `bytes` in canonical JSON

```python
# CORRECT - serialization needs type handling
def normalize_for_json(value):
    if isinstance(value, numpy.integer):
        return int(value)
    if isinstance(value, numpy.floating):
        return float(value)
    if isinstance(value, datetime):
        return value.isoformat()
    return value
```

### The Decision Test

Ask yourself these questions:

| Question | If Yes | If No |
|----------|--------|-------|
| Is this protecting against user-provided data values? | ✅ Wrap it | — |
| Is this at an external system boundary (API, file, DB)? | ✅ Wrap it | — |
| Would this fail due to a bug in code we control? | — | ❌ Let it crash |
| Am I adding this because "something might be None"? | — | ❌ Fix the root cause |

**If you're wrapping to hide a bug that "shouldn't happen," remove the wrapper and fix the bug.**

### Quick Reference: Wrap or Crash?

| Code Pattern | Wrap? | Reasoning |
|--------------|-------|-----------|
| `row["amount"] / row["quantity"]` | ✅ Yes | Their data values |
| `self._buffer / self._count` | ❌ No | Our initialization bug |
| `json.loads(api_response.text)` | ✅ Yes | External data |
| `json.loads(self._cached_config)` | ❌ No | Our cached data |
| `user_input.strip().lower()` | ✅ Yes | User input can be weird |
| `self._state.current_phase.name` | ❌ No | Our state machine |
| `external_db.query(sql)` | ✅ Yes | External system |
| `landscape.query.get_row(row_id)` | ❌ No | Our audit data |
| `row.get("optional_field")` | ⚠️ Depends | Only if schema says optional |
| `getattr(plugin, "process")` | ❌ No | Plugin interface contract |

## Summary: The Mental Model

1. **Whose data is it?**
   - Our data (Tier 1): Crash on anomaly
   - Pipeline data (Tier 2): Trust types, wrap value operations
   - External data (Tier 3): Validate everything at boundary

2. **Where is the boundary?**
   - Source plugins: Tier 3 → Tier 2 (validate, coerce, quarantine)
   - Transform external calls: Tier 3 boundary within Tier 2 context
   - Landscape writes: Tier 2 → Tier 1 (we control this, crash on bugs)

3. **What's the failure mode?**
   - User data problem: Quarantine row, continue pipeline, audit records problem
   - Our bug: Crash immediately, fix the code
   - For a transient outage, raise `PluginRetryableError` with `retryable=True`, `ConnectionError` or `TimeoutError` to request another attempt. A returned error goes straight to `on_error`.

4. **Is this defensive pattern hiding a bug?**
   - If removing the pattern would reveal a bug in our code: Remove it, fix the bug
   - If removing the pattern would crash on valid external data: Keep it
