"""Move the readiness path's fixed deadlines out of play for tests that are not about them.

GET /api/ready runs its work under three module-level wall-clock deadlines:

- ``PROBE_DEADLINE_SECONDS`` in ``elspeth.web.readiness`` (2.0 s): the
  per-probe deadline;
- ``_READINESS_ROUTE_COMPUTE_TIMEOUT_SECONDS`` in ``elspeth.web.app`` (4.5 s):
  the route's own timeout around the shared report computation;
- ``READINESS_REQUEST_TIMEOUT_SECONDS`` in ``elspeth.web.readiness`` (5.0 s):
  the bound on the whole report, which runs inside the route's timeout.

The route's timeout is deliberately shorter than the report's, leaving
headroom inside the public five-second contract, so in production the route
fires first. The raised values keep that order: probe < route < report.

A CPU- or disk-starved runner can take real work (a schema reflection, a
SQLite connection, a directory probe's fsync) past any one of them. Each then
replaces the answer the test asserts with a timeout result. A test that counts
reflections, or asserts success or an exact non-timeout detail, raises all
three here, so a deadline added to the path later needs one new line here
rather than one per test.

Scope: these are the deadlines on the SQLite path the unit tests use. The
PostgreSQL probe also sets its own statement, pool and connect timeouts inline
(``_probe_database_engine`` and ``_readiness_engine_kwargs`` in readiness.py);
this helper does not touch those.

Tests whose subject IS a deadline (test_readiness.py's probe-runner deadline
tests, test_app.py's hard-ceiling route test, all ``timing_sensitive``) must
not use this.
"""

from __future__ import annotations

import pytest

import elspeth.web.app as web_app
import elspeth.web.readiness as readiness


def raise_readiness_deadlines(monkeypatch: pytest.MonkeyPatch) -> None:
    """Raise every module-level deadline between GET /api/ready and its probes, keeping the shipped order."""
    monkeypatch.setattr(readiness, "PROBE_DEADLINE_SECONDS", 60.0)
    monkeypatch.setattr(web_app, "_READINESS_ROUTE_COMPUTE_TIMEOUT_SECONDS", 115.0)
    monkeypatch.setattr(readiness, "READINESS_REQUEST_TIMEOUT_SECONDS", 120.0)
