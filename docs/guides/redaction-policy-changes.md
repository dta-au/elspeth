# Composer Redaction Policy Changes — Governance Guide

**Audience.** Engineers modifying the composer redaction manifest
(`MANIFEST` in `src/elspeth/web/composer/redaction.py`) or the policy
snapshot (`tests/unit/web/composer/redaction_policy_snapshot.json`).

The authoritative control definition now lives in the redaction `MANIFEST` and
its policy snapshot tests. Historical spec and review context are preserved in
git history or maintainer-local archives; generated reviewer sidecars are not
required for day-to-day policy changes.

---

## When does this guide apply?

Any PR that modifies:

- `src/elspeth/web/composer/redaction.py` (manifest entries, summarizers,
  `MANIFEST` dict)
- `src/elspeth/web/composer/redaction_telemetry.py`
- `src/elspeth/web/composer/tools/` (promoted handler argument models)
- `tests/unit/web/composer/redaction_policy_snapshot.json`
- `tests/unit/web/composer/test_adequacy_guard.py`
- `tests/unit/web/composer/test_walk_model_schema.py`

Review the policy diff and the snapshot together when these files change.

---

## Mechanical gates

### 1. Policy-hash snapshot (primary control)

`tests/unit/web/composer/redaction_policy_snapshot.json` contains a
SHA-256 hash per manifest entry. The `test_adequacy_guard.py` test
module asserts the live manifest's hashes match the committed file.

Changes to the hashed schema walk, declarative key sets, summarizer key sets
or structured reason text flip the entry's hash. Commit the corresponding
snapshot change before CI goes green. Declarative summarizer callable bodies
are not hashed: changing a callable without changing its registered keys
requires direct behavior review and tests, even if the snapshot stays equal.
The shared implementation is `tests/unit/web/composer/_adequacy_helpers.py`.

Preview the snapshot after editing the manifest:

```bash
.venv/bin/python scripts/cicd/bootstrap_redaction_snapshot.py
```

Regenerate the snapshot after reviewing the dry-run output:

```bash
.venv/bin/python scripts/cicd/bootstrap_redaction_snapshot.py --write
```

### 2. Adequacy guard (CI-time, six assertions)

`tests/unit/web/composer/test_adequacy_guard.py` runs in the standard
pytest gate and asserts:

1. Registry-manifest set equality (every dispatch registry tool name
   has exactly one manifest entry; no orphans).
2. Per-entry shape walk via the shared `walk_model_schema` iterator.
3. Mass-copy uniqueness of declarative `HandlesNoSensitiveDataReason`
   text (no two tools may share the same `why_arguments_safe` or
   `why_responses_safe` string).
4. Policy-hash snapshot equality (live manifest hashes == committed
   snapshot file).
5. `extra="forbid"` on all type-driven argument models (prevents
   `arguments_canonical` / walker discrepancy).
6. Declarative policies handling sensitive data list every sensitive response
   key in `known_response_keys`.

---

## References

- `scripts/cicd/bootstrap_redaction_snapshot.py` — snapshot regeneration
- `tests/unit/web/composer/test_adequacy_guard.py` — manifest and snapshot checks
