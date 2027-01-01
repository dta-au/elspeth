# Test System Guide

Runner selection current as of 2026-09-05; suite layout last reviewed
2026-05-20.

ELSPETH's test system is a pytest suite with strict marker/config validation,
Hypothesis profiles, shared fixture factories, and directory-based test tiers.
The active source of truth for runner behavior is
[`pyproject.toml`](../../pyproject.toml), not this guide.

On 2026-09-05, `python -m pytest --collect-only -q` collected 47,462 pytest
items in this checkout, of which 276 carry the `testcontainer` marker and are
deselected by the default expression. Treat these numbers as a freshness
check, not a permanent contract.

## Runner Configuration

Pytest is configured in `pyproject.toml` under `[tool.pytest.ini_options]`.

Default behavior:

- Pytest uses 12 workers by default. Use `-n 0` for a single test, debugging, `-s` or benchmarks.
- Test discovery starts at `tests/`.
- `src` and `elspeth-lints/src` are on `pythonpath`.
- Strict marker and strict config checks are enabled.
- The default run excludes `slow`, `stress`, `performance`, `testcontainer`,
  `live_provider`, and `timing_sensitive` tests. CI splits this selection between the
  `Test` shards and the separate Landscape long-run proofs. A green `pytest tests/` does NOT cover `timing_sensitive`
  tests; run `pytest tests/ -m timing_sensitive -n 0` serially. The separate
  `timing-sensitive` CI job also excludes the other five markers.
- The `testcontainer` tests (real PostgreSQL 16 via testcontainers-python,
  Docker required) run in four whole-file shards, one at a time in CI.
  `Testcontainer (PostgreSQL contention proofs)` validates each shard's latest
  attempt against the `pytest tests/ -m testcontainer -n 0` selection. The
  selection is the whole tree, not only `tests/testcontainer/`: modules
  under `tests/integration/web/` also carry
  `testcontainer` marks. The run is serial because
  `tests/testcontainer/web/conftest.py` shares one TLS PostgreSQL container
  across the deployment-acceptance files and rejects xdist workers. Every
  PostgreSQL-backed suite obtains its server through one seam,
  `tests/helpers/postgres_target.py` (a gate refuses any other
  `PostgresContainer` construction): unset, it provisions a container per
  suite; with `ELSPETH_TEST_POSTGRES_URL` set to an admin-capable PostgreSQL
  URL (`sslmode=verify-full` + `sslrootcert=<file>` required by the
  deployment-acceptance files) the same selection runs against that server
  in a fresh database per suite, which is how the acceptance drivers record
  a `testcontainer-run` receipt against the PostgreSQL they provisioned.
- `.env` is loaded for integration-style tests that need local operator
  settings.

Useful commands:

```bash
python -m pytest
python -m pytest tests/unit
python -m pytest tests/integration
python -m pytest tests/property
python -m pytest tests/e2e
python -m pytest tests/performance -m "not slow and not live_provider and not testcontainer and not timing_sensitive" -n 0
python -m pytest tests/ -m testcontainer -n 0
python -m pytest tests/ -m timing_sensitive -n 0
python -m pytest --collect-only -q
```

Use the repository virtualenv for local checks:

```bash
.venv/bin/python -m pytest
```

## Suite Layout

Top-level test groups in the current tree:

- `tests/unit/` - focused behavior checks, including engine, web, plugin,
  lint, CLI, MCP, telemetry, and regression coverage.
- `tests/property/` - Hypothesis-driven invariants for audit, contracts,
  core, engine, plugins, sources, sinks, telemetry, and web behavior.
- `tests/integration/` - multi-component checks using real repositories,
  adapters, configuration, web services, and pipeline assembly paths.
- `tests/e2e/` - end-to-end pipeline, audit, external-system, example, and
  recovery paths.
- `tests/performance/` - benchmark, scalability, memory, and stress lanes.
- `tests/invariants/` - repository-level invariants that guard architecture
  and policy drift.
- `tests/fixtures/`, `tests/helpers/`, and `tests/strategies/` - shared test
  infrastructure, not product behavior suites.

The current tree also includes generated/golden coverage under `tests/golden/`.

## Markers

Registered markers include:

- `integration`
- `e2e`
- `performance`
- `stress`
- `slow`
- `composer_llm_eval`
- `chaosllm`
- `testcontainer`
- `timing_sensitive`

`tests/conftest.py` also auto-applies `e2e`, `performance`, and `stress`
markers from directory location after marker selection. Select by directory to include tests marked only by location. Integration-specific behavior lives in
`tests/integration/conftest.py`.

## Hypothesis Profiles

`tests/conftest.py` registers three profiles:

- `ci` - default profile, 100 examples.
- `nightly` - expanded profile, 1,000 examples.
- `debug` - small verbose profile, 10 examples.

Select a profile with:

```bash
HYPOTHESIS_PROFILE=debug python -m pytest tests/property
HYPOTHESIS_PROFILE=nightly python -m pytest tests/property
```

## Fixture And Factory Rules

Shared fixtures are intentionally centralized:

- `tests/conftest.py` owns root marker registration, Hypothesis profiles,
  runtime registry cleanup, and test-wide safety fixtures.
- Group-level `conftest.py` files own group-specific resources.
- `tests/fixtures/factories.py` re-exports production-type factories from
  `elspeth.testing` and defines test-only helpers.
- `tests/fixtures/plugins.py` owns canonical test plugins such as `ListSource`
  and `CollectSink`.
- `tests/strategies/` owns reusable Hypothesis strategies.

Use production assembly paths for integration, E2E, and performance tests. In
particular, do not hand-build execution graphs in higher-tier tests when the
behavior under test depends on configuration parsing, plugin discovery, or
runtime wiring.

## Safety Invariants

The root conftest enforces several project-specific safety properties:

- Tests refuse to run under `python -O` because optimized mode strips asserts.
- Runtime declaration-contract and Tier-1 registries are restored after each
  test and fail the test if membership leaks.
- Raw secrets are allowed in tests via environment override so local and CI
  behavior remain aligned.
- Production declaration-contract bootstrap is imported once per pytest process
  so xdist workers start from the same contract registry.

When adding tests around audit, tier-model, or config-contract behavior, prefer
fixtures and factories that exercise the production path. Tests that bypass the
path being protected can make broken production behavior look green.
