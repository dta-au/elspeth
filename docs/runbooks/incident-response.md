# Runbook: Incident Response

If you suspect unauthorised access, disclosure or damage to audit records,
stop here. Follow [incident response and continuity][security] before restarting
services or changing data.

[security]: ../security-assurance/13-incident-response-and-continuity.md

[Confirm the audit database](database-maintenance.md#assess-current-state) before using the example path `runs/audit.db`. The CLI default is `data/audit.db`.

---

## Severity Levels

| Level | Description | Response Time |
|-------|-------------|---------------|
| **P1** | Pipeline down, no data processing | Immediate |
| **P2** | Data quality issues, incorrect routing | < 1 hour |
| **P3** | Performance degradation, slow processing | < 4 hours |
| **P4** | Minor issues, cosmetic problems | Next business day |

---

## P1: Pipeline Down

### Symptoms
- Pipeline process not running
- No new rows being processed
- Health check failing

### Immediate Actions

1. **Check process status:**
   ```bash
   # Find elspeth processes
   ps aux | grep elspeth

   # Check Docker container
   docker ps -a | grep elspeth
   ```

2. **Check logs:**
   ```bash
   # Recent logs
   tail -100 /var/log/elspeth/pipeline.log

   # Docker logs
   docker logs elspeth --tail 100
   ```

3. **Check system resources:**
   ```bash
   # Disk space
   df -h

   # Memory
   free -h

   # CPU
   top -bn1 | head -20
   ```

4. **Check database connectivity:**
   ```bash
   sqlite3 -readonly runs/audit.db "SELECT run_id FROM runs LIMIT 1;"
   # or
   psql -d elspeth -c "SELECT 1;"
   ```

### Recovery Steps

1. **If the CLI process crashed**, work from the original directory with the
   original `settings.yaml`. For another filename, add `--settings` and its path
   to both commands. Confirm that it names the right Landscape database.

   ```bash
   umask 077
   elspeth resume "${RUN_ID:?set the run ID}"
   ```

   [Review eligibility and uncertain writes](resume-failed-run.md) before
   continuing. An unfinished request can be sent and charged again. Once safe,
   use `elspeth resume <RUN_ID> --execute`, substituting the checked ID.

   If a web server started the run and it is still `running`, restart the web
   server: it continues the run. `elspeth resume` refuses such a run. To take
   it over, stop Web recovery and [check the abandonment preview](resume-failed-run.md#this-run-was-started-by-the-web-service-and-is-still-running-there).

   A web run that cannot start or continue at this moment is not lost. The
   server logs `run_recovery_deferred` once for each run and cause, looks at
   the run again on each recovery pass, and logs
   `run_recovery_no_longer_deferred` when the cause is gone:

   | `cause` | What it means | What to do |
   |---------|---------------|------------|
   | `audit_store_unanswered` | The audit database gave no answer | Check the database if the cause stays |
   | `session_store_unanswered` | The Sessions database gave no answer | Check the database if the cause stays |
   | `pool_unanswered` | All database connections of the server were in use | Check the load if the cause stays |
   | `store_write_refused` | A database can be read but refuses writes | See **If disk full** below |
   | `file_store_unanswered` | The run's input, output or payload folder could not be read | Restore the file store |
   | `session_lease_lost` | The server lost its hold on the session during the pass | Nothing |
   | `secret_unavailable` | A credential or a local package of the run is missing | Restore it |

   `run_cancel_audit_record_not_read` means that a cancelled run could not be
   confirmed in the audit database. The cancel is kept, and a recovery pass
   finishes it. `run_recovery_candidate_failed` names any other error. It
   needs a repair if it stays.

2. **If disk full:**
   For `run_recovery_deferred` with cause `store_write_refused`, check free
   space and write rights on both the audit and session databases. The web
   server checks the run again on each recovery pass.
   `composer_operation.worker_poll_write_refused` says the same about the
   Sessions database: Composer requests wait until it can be written again.

   Stop writers and follow [Disk Full](database-maintenance.md#disk-full).
   Extend storage or move backups. Keep the payload files intact.

3. **If database locked:**
   ```bash
   # List processes using the file, then verify the lock holder
   fuser runs/audit.db
   # Restart or wait
   ```

### Post-Incident

1. Document the incident
2. Identify root cause
3. Implement preventive measures

---

## P2: Data Quality Issues

### Symptoms
- Rows appearing in wrong sink
- Unexpected quarantine volume
- Transform producing wrong values

### Investigation Steps

1. **Identify affected rows:**
   ```bash
   sqlite3 -readonly runs/audit.db "
     SELECT r.row_id, r.row_index, o.sink_name
     FROM token_outcomes o
     JOIN tokens t ON o.token_id = t.token_id
     JOIN rows r ON t.row_id = r.row_id
     WHERE o.run_id = '<RUN_ID>'
       AND o.sink_name = '<WRONG_SINK>'
     LIMIT 20;
   "
   ```

2. **Trace a sample row:**
   ```bash
   elspeth explain --run <RUN_ID> --row <ROW_ID> --database <path/to/audit.db>
   ```

3. **Check configuration:**
   ```bash
   sqlite3 -readonly runs/audit.db "
     SELECT settings_json FROM runs WHERE run_id = '<RUN_ID>';
   " | python -m json.tool
   ```

4. **Compare with expected:**
   - Review gate conditions
   - Check source data format
   - Verify transform logic

### Common Causes

| Symptom | Likely Cause | Fix |
|---------|--------------|-----|
| All rows to one sink | Gate condition always true/false | Check comparison operators |
| Wrong field values | Transform bug | Review transform config |
| High quarantine rate | Schema mismatch | Check source data format |
| Type coercion issues | Missing schema field types | Add explicit types in source schema |

### Remediation

1. Fix configuration
2. Re-run affected data subset
3. Verify with `explain` command

---

## P3: Performance Degradation

### Symptoms
- Processing slower than normal
- High memory usage
- Database queries timing out

### Investigation Steps

1. **Check source row creation rate:**
   ```bash
   sqlite3 -readonly runs/audit.db "
     SELECT
       strftime('%Y-%m-%d %H:%M', created_at) as minute,
       COUNT(*) as rows_per_minute
     FROM rows
     WHERE run_id = '<RUN_ID>'
     GROUP BY minute
     ORDER BY minute DESC
     LIMIT 30;
   "
   ```

2. **Check for bottlenecks:**
   ```bash
   # External call timing from the audit database
   sqlite3 -readonly runs/audit.db "
     SELECT c.call_type, c.status, COUNT(*) AS calls,
            AVG(c.latency_ms) AS avg_latency_ms,
            AVG(c.limiter_wait_ms) AS avg_limiter_wait_ms
     FROM calls c
     LEFT JOIN node_states s ON s.state_id = c.state_id
     LEFT JOIN operations o ON o.operation_id = c.operation_id
     WHERE COALESCE(s.run_id, o.run_id) = '<RUN_ID>'
     GROUP BY c.call_type, c.status
     ORDER BY avg_latency_ms DESC;
   "

   # Database query plan
   sqlite3 -readonly runs/audit.db "EXPLAIN QUERY PLAN SELECT * FROM node_states ns JOIN tokens t ON ns.token_id = t.token_id WHERE t.row_id = 'xxx';"
   ```

3. **Check rate limiting.** Compare the measured waits with the run's
   effective limits. Each average excludes unmeasured values. A refusal
   before dispatch contributes a wait and no provider latency.
   ```bash
   sqlite3 -readonly runs/audit.db "SELECT rate_limit_policy_json FROM runs WHERE run_id = '<RUN_ID>';"
   ```

### Common Causes

| Symptom | Likely Cause | Fix |
|---------|--------------|-----|
| Steady slowdown | Database bloat | [Check slow queries](database-maintenance.md#slow-queries) |
| Sudden slowdown | External API throttling | Check rate limits |
| Memory growth | Large payloads | Check payload sizes |
| CPU spike | Complex transforms | Profile transform code |

### Quick Fixes

1. **Raise the transform concurrency cap** (for live runs limited by the cap):
   ```yaml
   concurrency:
     max_workers: 16
   ```

2. **Adjust rate limits** (if API-throttled):
   ```yaml
   rate_limit:
     services:
       openrouter:
         requests_per_minute: 30
   ```

3. Stop writers and verify a backup before [database maintenance](database-maintenance.md#vacuum-and-analyze).

---

## P4: Minor Issues

### Common Issues

**Logs too verbose:**
- Remove the global `--verbose` flag to return from DEBUG to INFO

**Disk usage growing:**
- Check [payload storage and capacity](database-maintenance.md#payload-retention).

**Cosmetic TUI issues:**
- Check terminal compatibility
- Use direct database queries for non-interactive environments

---

## Communication Templates

### Initial Response

```
INCIDENT: [P1/P2/P3] [Brief Description]
TIME: [Timestamp]
STATUS: Investigating

Impact: [What's affected]
Current Action: [What you're doing]
ETA: [When you expect update]
```

### Resolution

```
INCIDENT RESOLVED: [Brief Description]
TIME: [Timestamp]

Root Cause: [What happened]
Resolution: [What fixed it]
Prevention: [What changes will prevent recurrence]
```

---

## Escalation Path

| Condition | Escalate To |
|-----------|-------------|
| P1 not resolved in 30 min | Engineering lead |
| Data integrity concerns | Data team lead + compliance |
| Security incident | [Incident response and continuity][security] |
| External API issues | Vendor support |

---

## Post-Incident Checklist

- [ ] Document timeline of events
- [ ] Identify root cause
- [ ] Document resolution steps
- [ ] Create tickets for follow-up work
- [ ] Update runbooks if needed
- [ ] Schedule post-mortem (for P1/P2)
- [ ] Communicate resolution to stakeholders

---

## See Also

- [Security incidents][security]

- [Resume Failed Run](resume-failed-run.md)
- [Investigate Routing](investigate-routing.md)
- [Database Maintenance](database-maintenance.md)
