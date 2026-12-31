# ChaosLLM MCP Server

The ChaosLLM MCP server provides Claude-optimized analysis tools for investigating test results. Tools pre-compute insights and return concise summaries designed for LLM consumption.

This CLI is provided by the `errorworks` package and was checked against the installed `chaosllm-mcp` command on 2026-05-20.

## Starting the Server

```bash
# Look for chaosllm-metrics.db here, then in ./runs
chaosllm-mcp

# Specify database explicitly
chaosllm-mcp --database ./chaosllm-metrics.db
```

## Tool Reference

### High-Level Analysis Tools

These tools provide pre-computed insights with a summary and structured fields.

#### `diagnose()`

**First tool to call.** One-paragraph diagnostic summary.

**Returns:**
- Total requests and success rate
- Top 3 error types with counts
- Detected patterns (bursts, anomalies)
- AIMD throttle assessment

**Example output:**
```json
{
  "summary": "10 requests, 80.0% success. Top errors: rate_limit (2). Patterns: none. AIMD: MODERATE: Noticeable 429s, AIMD should be adjusting.",
  "status": "OK",
  "total_requests": 10,
  "success_rate_pct": 80,
  "rate_limit_pct": 20,
  "top_errors": [
    [
      "rate_limit",
      2
    ]
  ],
  "patterns_detected": [],
  "aimd_assessment": "MODERATE: Noticeable 429s, AIMD should be adjusting"
}
```

#### `analyze_aimd_behavior()`

Analyzes AIMD throttle effectiveness during test.

**Returns:**
- Number of detected burst periods
- Average recovery in time buckets
- Throughput during vs outside bursts
- Assessment of AIMD effectiveness

**Example output:**
```json
{
  "summary": "Detected 1 burst period(s). Avg recovery: 2.0 buckets. Throughput degradation: 100.0%. Backoff: MODERATE: Some 429s, backoff could be more aggressive.",
  "burst_count": 1,
  "avg_recovery_buckets": 2,
  "throughput_degradation_pct": 100,
  "backoff_ratio": 0.2,
  "backoff_assessment": "MODERATE: Some 429s, backoff could be more aggressive",
  "normal_throughput_avg": 1,
  "burst_throughput_avg": 0
}
```

#### `analyze_errors()`

Groups errors by category with counts and timing.

**Returns:**
- Errors grouped by type
- Count and percentage for each
- Counts and percentages by status code
- Sample timestamps by error type

**Example output:**
```json
{
  "summary": "Error rate: 20.0%. Top types: rate_limit(2). Total errors: 2/10.",
  "total_requests": 10,
  "total_errors": 2,
  "error_rate_pct": 20,
  "by_error_type": [
    {
      "type": "rate_limit",
      "count": 2,
      "pct": 20
    }
  ],
  "by_status_code": [
    {
      "status_code": 429,
      "count": 2,
      "pct": 20
    }
  ],
  "sample_timestamps": {
    "rate_limit": [
      "2026-01-30T10:15:04+00:00",
      "2026-01-30T10:15:05+00:00"
    ]
  }
}
```

#### `analyze_latency()`

Latency statistics and correlation with errors.

**Returns:**
- p50, p95, p99 latency values
- Assessment of latency during rate limiting
- Slow request count and threshold

**Example output:**
```json
{
  "summary": "p50=10ms, p95=20ms, p99=20ms. Slow requests (>40ms): 0. Error correlation: HIGH: Latency increases during error periods.",
  "p50_ms": 10,
  "p95_ms": 20,
  "p99_ms": 20,
  "avg_ms": 12,
  "max_ms": 20,
  "slow_threshold_ms": 40,
  "slow_count": 0,
  "error_correlation": "HIGH: Latency increases during error periods"
}
```

#### `find_anomalies()`

Auto-detects unusual patterns that may indicate issues.

**Returns:**
- Unexpected status codes
- Throughput cliffs (sudden drops)
- Error clustering
- Periods with no successes

**Example output:**
```json
{
  "summary": "Detected 1 anomaly(ies): zero_success_periods.",
  "anomaly_count": 1,
  "anomalies": [
    {
      "type": "zero_success_periods",
      "bucket_count": 2
    }
  ]
}
```

### Drill-Down Tools

For investigating specific areas in detail.

#### `get_burst_events()`

Detailed burst period analysis.

**Returns:**
- All detected burst periods
- Before/during/after statistics for each
- Average successes and latency, plus rate-limit and capacity error counts during the burst

**Example output:**
```json
{
  "burst_count": 1,
  "burst_events": [
    {
      "start_bucket": "2026-01-30T10:15:04+00:00",
      "end_bucket": "2026-01-30T10:15:05+00:00",
      "duration_buckets": 2,
      "before": {
        "avg_success": 1,
        "avg_latency_ms": 10
      },
      "during": {
        "avg_success": 0,
        "avg_latency_ms": 20,
        "total_rate_limited": 2,
        "total_capacity_errors": 0
      },
      "after": {
        "avg_success": 1,
        "avg_latency_ms": 10
      }
    }
  ]
}
```

#### `get_error_samples(error_type, limit=5)`

Retrieve sample requests for a specific error type.

**Parameters:**
- `error_type`: Type of error to sample (e.g., "rate_limit", "capacity_529")
- `limit`: Maximum samples to return (default 5)

**Example:**
```
get_error_samples("rate_limit", limit=3)
```

**Returns:**
```json
{
  "error_type": "rate_limit",
  "sample_count": 2,
  "samples": [
    {
      "request_id": "req-5",
      "timestamp_utc": "2026-01-30T10:15:05+00:00",
      "endpoint": "/v1/chat/completions",
      "status_code": 429,
      "latency_ms": 20,
      "deployment": null,
      "model": "gpt-4"
    },
    {
      "request_id": "req-4",
      "timestamp_utc": "2026-01-30T10:15:04+00:00",
      "endpoint": "/v1/chat/completions",
      "status_code": 429,
      "latency_ms": 20,
      "deployment": null,
      "model": "gpt-4"
    }
  ]
}
```

#### `get_time_window(start_sec, end_sec)`

Statistics for a specific time range (Unix timestamps in seconds).

**Parameters:**
- `start_sec`: Inclusive start in Unix seconds
- `end_sec`: Exclusive end in Unix seconds

**Example:**
```
get_time_window(1769768100, 1769768110)
```

**Returns:**
```json
{
  "window": {
    "start": "2026-01-30T10:15:00+00:00",
    "end": "2026-01-30T10:15:10+00:00"
  },
  "total_requests": 10,
  "success_count": 8,
  "rate_limited_count": 2,
  "capacity_error_count": 0,
  "avg_latency_ms": 12,
  "errors_by_type": {
    "rate_limit": 2
  }
}
```

### Raw Access Tools

For ad-hoc investigation when the high-level tools aren't enough.

#### `query(sql)`

Execute read-only SQL against the metrics database.

**Parameters:**
- `sql`: SELECT query (defaults to 100 rows if LIMIT is absent)

**Safety:**
- Only SELECT statements allowed
- DROP, DELETE, UPDATE, INSERT blocked
- A supplied LIMIT is preserved

**Example:**
```sql
SELECT endpoint, COUNT(*) as count, AVG(latency_ms) as avg_latency
FROM requests
WHERE status_code = 429
GROUP BY endpoint
```

#### `describe_schema()`

Returns the database schema for writing custom queries.

**Returns:**
- Table names
- Column definitions with types
- Primary keys

## Common Workflows

### Quick Diagnostics

```
1. diagnose()           → Overview of what happened
2. analyze_errors()     → If error rate is high
3. analyze_aimd_behavior() → If testing AIMD
```

### Investigating a Failure

```
1. diagnose()                    → Identify the problem area
2. find_anomalies()              → Check for unexpected issues
3. get_error_samples("error_type") → Get specific examples
4. get_time_window(start, end)   → Focus on problem period
```

### AIMD Stress Test Analysis

```
1. diagnose()                → Overall health check
2. analyze_aimd_behavior()   → Average recovery and effectiveness
3. get_burst_events()        → Detailed burst-by-burst analysis
4. analyze_latency()         → Latency impact during throttling
```

### Custom Investigation

```
1. describe_schema()    → Understand available data
2. query("SELECT ...")  → Custom analysis
```

## Claude Code Integration

The MCP server is designed for Claude Code's context constraints:

- **Concise outputs** - High-level tools include a summary when data is available
- **Pre-computed insights** - Analysis done server-side, not in context
- **Progressive detail** - Start with `diagnose()`, drill down as needed
- **Structured JSON** - Easy to parse and reference

### Example Claude Code Session

```
User: "The AIMD stress test failed. What went wrong?"

Claude: Let me analyze the test results.
[calls diagnose()]

The test ran 10 requests with an 80% success rate. Both errors were rate_limit.
The AIMD assessment shows "MODERATE" pressure.

Let me check the AIMD behavior specifically.
[calls analyze_aimd_behavior()]

I see one burst and an average recovery of two buckets.

[calls get_burst_events()]

The burst lasted two buckets with no successes. Average successes per bucket
returned to one afterwards.
```

## Database Location

The MCP server needs access to the SQLite metrics database created by ChaosLLM:

```bash
# Metrics are in memory by default. Choose a file for MCP analysis.
chaosllm serve --database=./chaosllm-metrics.db

# In a second terminal
chaosllm-mcp --database=./chaosllm-metrics.db

# Custom location
chaosllm serve --database=/path/to/metrics.db
chaosllm-mcp --database=/path/to/metrics.db

# In pytest fixtures
chaosllm_server.metrics_db  # Returns Path to the database
```
