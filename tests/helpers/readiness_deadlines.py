"""Move the readiness path's fixed deadlines out of play for tests that are not about them.

GET /api/ready runs its work under three fixed wall-clock deadlines, nested
outermost first:

- ``_READINESS_ROUTE_COMPUTE_TIMEOUT_SECONDS`` in ``elspeth.web.app``: the
  route's own timeout around the shared report computation;
- ``READINESS_REQUEST_TIMEOUT_SECONDS`` in ``elspeth.web.readiness``: the
  bound on the whole report;
- ``PROBE_DEADLINE_SECONDS`` in ``elspeth.web.readiness``: the per-probe
  deadline.

A CPU- or disk-starved runner can take real work (a schema reflection, a
SQLite connection, a directory probe's fsync) past any one of them. Each then
replaces the answer the test asserts with a timeout result. A test that counts
reflections, or asserts success or an exact non-timeout detail, raises all
three here, so a deadline added to the path later needs one new line here
rather than one per test.

Tests whose subject IS a deadline (test_readiness.py's probe-runner deadline
tests, test_app.py's hard-ceiling route test, all ``timing_sensitive``) must
not use this.
"""

from __future__ import annotations

import pytest

import elspeth.web.app as web_app
import elspeth.web.readiness as readiness


def raise_readiness_deadlines(monkeypatch: pytest.MonkeyPatch) -> None:
    """Raise every fixed deadline between GET /api/ready and its probes, keeping their nesting."""
    monkeypatch.setattr(web_app, "_READINESS_ROUTE_COMPUTE_TIMEOUT_SECONDS", 180.0)
    monkeypatch.setattr(readiness, "READINESS_REQUEST_TIMEOUT_SECONDS", 120.0)
    monkeypatch.setattr(readiness, "PROBE_DEADLINE_SECONDS", 60.0)
