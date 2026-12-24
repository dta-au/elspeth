"""Positive production proof and mutation controls for payload transaction ownership."""

from __future__ import annotations

import ast
import textwrap
from collections.abc import Sequence

import pytest

from tests.unit.architecture import _payload_transaction_owners as owners
from tests.unit.architecture import test_web_landscape_mutation_fencing as gate
from tests.unit.architecture._payload_transaction_owners import (
    _phase_owner,
    _unit_problems,
    ledger_ownership_problems,
    proven_ledger_writers,
)

_P = gate._PAYLOAD_LEDGER_PREFIX
_L = gate._LANDSCAPE_PREFIX
type _Graph = tuple[tuple[gate.SourceUnit, ...], tuple[gate.DmlIdentity, ...]]


@pytest.fixture(scope="module")
def graph() -> _Graph:
    units = gate._production_units()
    return units, gate.scan_dml_identities(units)


def test_ledger_ownership_covers_writers_and_relays_only(graph: _Graph) -> None:
    units, dml = graph
    proven = proven_ledger_writers(units, dml)
    writers = {
        (s.path, s.symbol) for s in dml if s.path.startswith(_P) and s.table in gate._PAYLOAD_LEDGER_TABLES
    } - gate._PAYLOAD_PROVISIONING_WRITERS
    assert writers and writers <= proven, ledger_ownership_problems(units, dml)
    assert (_P + "closure.py", "_discover") in proven
    assert (_P + "publication.py", "store_staged_rows_on") in proven
    assert (_P + "publication.py", "publish_staging_on") not in proven
    assert (_P + "inline.py", "_register_on") in proven
    assert (_P + "inline.py", "_settle") not in proven
    assert (_P + "retirement.py", "_mark") not in proven
    assert (_P + "store.py", "LedgerStore._claim") not in proven
    assert not proven & gate._PAYLOAD_PROVISIONING_WRITERS
    assert all(path.startswith(_P) for path, _ in proven)


def _change(units: Sequence[gate.SourceUnit], path: str, before: str, after: str) -> tuple[gate.SourceUnit, ...]:
    original = next(u for u in units if u.path == path)
    assert before in original.source
    changed = gate._parse_source(path, original.source.replace(before, after, 1))
    return tuple(changed if u is original else u for u in units)


@pytest.mark.parametrize(
    ("module", "before", "after"),
    [
        ("seat", "changed = conn.execute(", "changed = other.execute("),
        ("seat", "while remaining:", "while True:"),
        ("seat", "_PAGE = 100", "_PAGE = 100000"),
        ("closure", "or not 1 <= limit <= 100:", "or not 1 <= limit:"),
        ("closure", "def advance_closure_on(conn: Connection", "def advance_closure_on(other: Connection"),
        ("cleanup", "reap_on(conn, scope.binding,", "reap_on(other, scope.binding,"),
        ("cleanup", "before_binding=lock", "before_binding=other"),
        ("cleanup", "expire_pin_on(conn, scope.binding, pin)", "expire_pin_on(other, scope.binding, pin)"),
        (
            "pins",
            "_renew_live_pin(conn, pin, page=page, contiguous=contiguous)",
            "_renew_live_pin(other, pin, page=page, contiguous=contiguous)",
        ),
        ("store", "renew_staging_on(conn, self.binding, self.authority)", "renew_staging_on(other, self.binding, self.authority)"),
        ("inheritance", "renew_staging_on(conn, binding, stage)", "renew_staging_on(other, binding, stage)"),
        ("cleanup", "return min(limit, _PAGE)", "return limit"),
        ("closure", "_add_member(conn, plan, sha256,", "_add_member(other, plan, sha256,"),
        ("closure", "from sqlalchemy import ColumnElement, Connection", "from foreign import ColumnElement, Connection"),
        ("closure", "_add_member(conn, plan, sha256,", "conn = other\n    _add_member(conn, plan, sha256,"),
        ("closure", "_add_member(conn, plan, sha256,", "with db.write_connection() as other:\n        _add_member(conn, plan, sha256,"),
        ("attempts", "remaining -= len(ids)", "remaining += len(ids)"),
        ("attempts", "conn.execute(update.where(", "other.execute(update.where("),
        ("arbitration", "saved = conn.execute(", "saved = other.execute("),
        ("store", "partial(self._authorize, admitting=True)", "partial(self._authorize, admitting=False)"),
        (
            "store",
            "partial(scope.transaction, before_binding=self._authorize,",
            "partial(other.transaction, before_binding=self._authorize,",
        ),
        ("store", "from functools import partial", "from foreign import partial"),
        ("store", "from elspeth.core.landscape.run_coordination_repository import", "from foreign import"),
        (
            "store",
            "from elspeth.core.payload_ledger.admission import resolve_run_authority_on",
            "from foreign import resolve_run_authority_on",
        ),
        ("publication", "require_seals_on(conn, binding, authority, seals)", "require_seals_on(other, binding, authority, seals)"),
        ("attempts", "now = require_authority_on(conn, binding, authority)", "now = require_authority_on(other, binding, authority)"),
        ("runtime", "publish_receipt_page_on(\n                conn,", "publish_receipt_page_on(\n                other,"),
        ("landscape/execution/result_payloads", "publish_page_on(conn, evidence)", "publish_page_on(other, evidence)"),
        ("publication", "require_authority_on(conn, binding, authority)", "require_authority_on(other, binding, authority)"),
        (
            "publication",
            "from elspeth.core.payload_ledger.authority import _require_writer, require_authority_on",
            "from foreign import _require_writer, require_authority_on",
        ),
        (
            "store",
            "from elspeth.core.payload_ledger.durability import durable_phase, durable_transaction",
            "from foreign import durable_phase, durable_transaction",
        ),
        ("store", "return claim_on(conn,", "return claim_on(other,"),
        ("store", "return claim_on(conn,", "conn.commit()\n            return claim_on(conn,"),
        ("store", "body=claim,", "body=other,"),
        ("store", "def claim(conn: Connection)", "def claim(other: Connection)"),
        ("grants", "confirm=confirm, transaction=self._transaction", "confirm=confirm, transaction=other._transaction"),
        ("rejections", "partial(_transaction, ledger.db,", "partial(_transaction, other.db,"),
        ("rejections", "ledger._authorize(conn)", "ledger._authorize(other)"),
        ("executor", "transaction=self.scope.transaction, confirm=confirm", "transaction=scope.transaction, confirm=confirm"),
        ("executor", "before_binding=lock_holder", "before_binding=other"),
        ("executor", "closure.begin_closure_on(conn,", "closure.begin_closure_on(other,"),
        ("executor", ".limit(joined.batch_limit + 1)", ".limit(joined.batch_limit)"),
        ("executor", "issuance.close_epoch_on(conn,", "issuance.close_epoch_on(other,"),
        (
            "executor",
            "issuance.transfer_on(conn, self.binding, previous, issuer.epoch, proof=proof)",
            "issuance.transfer_on(other, self.binding, previous, issuer.epoch, proof=proof)",
        ),
        ("executor", "proof = supervisor.proof_for(pending)", "proof = supervisor.proof_for(other)"),
        ("executor", "if state != PayloadPermitState.ISSUING:", "if state == PayloadPermitState.ISSUING:"),
        ("executor", "self._quarantine_on(conn, previous.member.work_id)", "self._quarantine_on(other, previous.member.work_id)"),
        ("executor", "range(self.policy.disposition_attempts):", "range(100000):"),
        ("executor", "from elspeth.core.landscape.transaction_ownership import", "from foreign import"),
        (
            "executor",
            "with durable_transaction(self.db, transaction=self.scope.transaction, confirm=confirm) as conn:",
            "with durable_transaction(self.db, transaction=self.scope.transaction, confirm=confirm) as unrelated:",
        ),
        ("effects", "issuance.issue_on(conn,", "issuance.issue_on(other,"),
        ("runtime", "return publish_on(\n            conn,", "return publish_on(\n            other,"),
        ("runtime", "inline.record_on(conn, decision, () if", "inline.record_on(other, decision, () if"),
        ("runtime", "inline.record_on(conn, decision, ())", "inline.record_on(other, decision, ())"),
        ("runtime", "inline.record_on(conn, _decide_page_on(conn, part), ())", "inline.record_on(other, _decide_page_on(conn, part), ())"),
        ("runtime", "publish_page_on(conn, (self,))", "publish_page_on(other, (self,))"),
        ("landscape/data_flow/tokens", "rebound.require_prior_on(conn)", "rebound.require_prior_on(other)"),
        ("landscape/data_flow/tokens", "_require_prior_on(conn, effect_publication,", "_require_prior_on(other, effect_publication,"),
        ("landscape/execution_repository", "publication.require_prior_on(conn)", "publication.require_prior_on(other)"),
        ("landscape/scheduler/payloads", "prepared.require_prior_on(conn)", "prepared.require_prior_on(other)"),
        (
            "inline",
            "_register_on(conn, owner.binding, missing, _clock(view), frozenset(view.rows), view.open_installs())",
            "_register_on(other, owner.binding, missing, _clock(view), frozenset(view.rows), view.open_installs())",
        ),
        ("inline", "owner._authorize(conn)", "owner._authorize(other)"),
        (
            "inline",
            "_register_on(conn, decision.binding, decision.staged, decision.now, decision.present, decision.open_installs)",
            "_register_on(other, decision.binding, decision.staged, decision.now, decision.present, decision.open_installs)",
        ),
        ("inline", "write_publications_on(conn, receipts, decision.now)", "write_publications_on(other, receipts, decision.now)"),
        (
            "inline",
            "with conn.begin_nested():\n        _record_on(conn, decision, receipts)",
            "with other.begin_nested():\n        _record_on(conn, decision, receipts)",
        ),
        ("inline", "conn.execute(\n        attempts.insert(),", "other.execute(\n        attempts.insert(),"),
        ("inline", "durability import POSTGRES_DURABILITY_COLUMNS,", "foreign import POSTGRES_DURABILITY_COLUMNS,"),
        (
            "landscape/run_lifecycle_repository",
            "with admit_run_on(\n                    conn,",
            "with admit_run_on(\n                    other,",
        ),
        ("landscape/data_flow/tokens", "self.publication.publish_on(conn)", "self.publication.publish_on(other)"),
        ("landscape/scheduler/payloads", "prepared.publish_on(conn)", "prepared.publish_on(other)"),
        (
            "landscape/scheduler/leases",
            "scoped.publish_on(conn, prepared, work_item=claimed",
            "conn = other\n            scoped.publish_on(conn, prepared, work_item=claimed",
        ),
    ],
)
def test_ledger_owner_requires_exact_connection_and_opener(graph: _Graph, module: str, before: str, after: str) -> None:
    units, dml = graph
    path = (_L + module.removeprefix("landscape/") if module.startswith("landscape/") else _P + module) + ".py"
    unexpected = proven_ledger_writers(_change(units, path, before, after), dml)
    assert not unexpected


_PHASE = """
from sqlalchemy import Connection
from elspeth.core.payload_ledger.durability import durable_phase

def owner(db, deadline, opener, check):
    def body(conn: Connection) -> int:
        return write_on(conn)

    return durable_phase(db, deadline, "claim", transaction=opener, body=body, confirm=check)
"""


def _phase_owner_name(source: str) -> str | None:
    unit = gate._parse_source(_P + "example.py", source)
    call = next(n for n in ast.walk(unit.tree) if isinstance(n, ast.Call) and gate._dotted_name(n.func) == "write_on")
    found = _phase_owner(call, gate._resolver_for_unit(unit))
    return None if found is None else found.name


def test_a_phase_body_belongs_to_the_function_that_runs_the_phase() -> None:
    assert _phase_owner_name(_PHASE) == "owner"


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("from elspeth.core.payload_ledger.durability import durable_phase", "from foreign import durable_phase"),
        ("body=body,", "body=lambda conn: body(conn),"),
        ("body=body,", "body=other,"),
        ("transaction=opener, body=body,", "transaction=opener, confirm=body,"),
        ('"claim", transaction=opener, body=body, confirm=check', '"claim", **{"transaction": opener, "body": body, "confirm": check}'),
        ("def body(conn: Connection)", "def body(conn)"),
        ("def body(conn: Connection)", "def body(other: Connection)"),
        ("def body(conn: Connection)", "def body(conn: Connection, extra=None)"),
        ("def body(conn: Connection)", "def body(conn: Connection, *more)"),
        ("        return write_on(conn)", "        conn = db.engine.connect()\n        return write_on(conn)"),
        ("    return durable_phase(", "    body(db.engine.connect())\n    return durable_phase("),
        ("        return write_on(conn)", "        with db.write_connection() as other:\n            return write_on(other)"),
        ("        return write_on(conn)", "        return (lambda: write_on(conn))()"),
        ("    return durable_phase(", "    db.later = body\n    return durable_phase("),
        ("    return durable_phase(", "    prepare(db)\n    return durable_phase("),
        ("    return durable_phase(", "    if db:\n        return durable_phase("),
        ("transaction=opener, body=body, confirm=check)", "transaction=opener, body=body, confirm=check).value"),
        ("    return durable_phase(", "    return body\n    durable_phase("),
        ("    return durable_phase(", "    body = other\n    return durable_phase("),
        (
            "    return durable_phase(",
            "    for _ in range(2):\n        durable_phase(db, deadline, 'claim', transaction=opener, body=body, confirm=check)\n    return other(",
        ),
        ("    return durable_phase(", "    return 0\n    durable_phase("),
        ("    def body(conn: Connection)", "    @wrapped\n    def body(conn: Connection)"),
        (
            "    def body(conn: Connection) -> int:\n        return write_on(conn)",
            "    if db:\n        def body(conn: Connection) -> int:\n            return write_on(conn)",
        ),
    ],
)
def test_a_phase_body_needs_its_exact_form(before: str, after: str) -> None:
    assert before in _PHASE
    assert _phase_owner_name(_PHASE.replace(before, after, 1)) is None


_CLAIM = "return claim_on(conn, self.binding, self.authority, attempt_id=uuid4().hex, members=requests)"
_PHASE_CALL = "        return durable_phase(\n            self.db,\n            deadline,"


def _store_problems(graph: _Graph, monkeypatch: pytest.MonkeyPatch, before: str, after: str) -> tuple[str, ...]:
    """Change the store and rebind its owners' fingerprints, so that only the rules on the form can object."""
    units, _ = graph
    (changed,) = (u for u in _change(units, _P + "store.py", before, after) if u.path == _P + "store.py")
    for node in ast.walk(changed.tree):
        if isinstance(node, ast.FunctionDef) and (symbol := "store." + gate._symbol(node)) in owners._SHAPES:
            monkeypatch.setitem(owners._SHAPES, symbol, owners._fingerprint(node))
    return _unit_problems(changed)


def test_a_rebound_fingerprint_admits_a_change_that_keeps_the_form(graph: _Graph, monkeypatch: pytest.MonkeyPatch) -> None:
    assert not _store_problems(
        graph, monkeypatch, "attempt_id=uuid4().hex, members=requests)", "attempt_id=uuid4().hex.lower(), members=requests)"
    )


@pytest.mark.parametrize(
    ("before", "after"),
    [
        # A second connection from the closure, in place of the one handed in and beside it.
        (_CLAIM, _CLAIM.replace("claim_on(conn,", "claim_on(scope.other,")),
        (_CLAIM, "claim_on(scope.other, self.binding, self.authority, attempt_id=uuid4().hex, members=requests)\n            " + _CLAIM),
        (_CLAIM, "with self.db.write_connection() as other:\n                " + _CLAIM.replace("claim_on(conn,", "claim_on(other,")),
        # A body that is kept or handed out and can be called later, outside the phase.
        (_PHASE_CALL, "        self._later = claim\n" + _PHASE_CALL),
        (_PHASE_CALL, "        return claim\n" + _PHASE_CALL.replace("return ", "")),
        ("            body=claim,", "            body=self._keep(claim),"),
        ("            body=claim,", "            body=lambda conn: claim(conn),"),
        ("            body=claim,\n            confirm=self._matches,", "            body=self._matches,\n            confirm=claim,"),
        # A body that is not handed to the bounded phase of the ledger.
        (_PHASE_CALL, _PHASE_CALL.replace("durable_phase", "other_phase")),
        (
            "        def claim(conn: Connection) -> PendingAttempt:",
            "        def claim(conn: Connection, other: Connection = None) -> PendingAttempt:",
        ),
        (_CLAIM, "conn.commit()\n            " + _CLAIM),
    ],
)
def test_a_phase_body_is_refused_by_its_form_when_its_fingerprint_is_rebound(
    graph: _Graph, monkeypatch: pytest.MonkeyPatch, before: str, after: str
) -> None:
    assert _store_problems(graph, monkeypatch, before, after)


@pytest.mark.parametrize(
    "source",
    [
        "from elspeth.core.payload_ledger.attempts import reap_on as reap\ndef unexpected(conn): reap(conn, binding, attempt_id=attempt)",
        "from elspeth.core.payload_ledger import closure as owner\ndef unexpected(conn): owner.admit_closure_on(conn, binding, plan)",
        "from elspeth.core.payload_ledger.discrepancy import clear_quarantine_on\ndef unexpected(): return clear_quarantine_on",
        "import elspeth.core.payload_ledger.attempts as ledger\ndef unexpected(conn): ledger.claim_on(conn, binding, authority)",
        "from elspeth.core.payload_ledger import pins\ndef unexpected(conn): return partial(pins.release_pin_on, conn)",
        "from elspeth.core.payload_ledger.closure import admit_closure_on as exported\n__all__ = ['exported']",
        "from elspeth.core.payload_ledger.attempts import *\ndef unexpected(conn): reap_on(conn, binding, attempt_id=attempt)",
        "def unexpected(conn): prepared.publish_on(conn)",
        "def unexpected(conn): prepared.require_prior_on(conn)",
        "from elspeth.core.payload_ledger import inline\ndef unexpected(conn): inline.record_on(conn, decision, ())",
    ],
)
def test_unknown_caller_or_callable_escape_requires_review(graph: _Graph, source: str) -> None:
    units, dml = graph
    extra = gate._parse_source("src/elspeth/web/extra.py", source)
    unexpected = proven_ledger_writers((*units, extra), dml)
    assert not unexpected


def test_ledger_requires_one_unconditional_definition(graph: _Graph) -> None:
    units, _ = graph
    unit = next(u for u in units if u.path == _P + "attempts.py")
    original, marker, body = unit.source.partition("def reap_on(")
    assert marker
    assert not _unit_problems(unit)
    operation = marker + body
    conditional = original + "if False:\n" + textwrap.indent(operation, "    ")
    assert _unit_problems(gate._parse_source(unit.path, conditional))
    assert _unit_problems(gate._parse_source(unit.path, unit.source + "\n" + operation))


def test_ledger_owner_rejects_missing_or_repeated_evidence(graph: _Graph) -> None:
    units, dml = graph
    claims = next(s for s in dml if s.path == _P + "attempts.py" and s.symbol == "claim_on")
    issuer = next(u for u in units if u.path == _P + "effects.py")
    assert not proven_ledger_writers(tuple(u for u in units if u is not issuer), dml)
    assert not proven_ledger_writers((*units, issuer), dml)
    assert not proven_ledger_writers(units, tuple(s for s in dml if s is not claims))
    assert not proven_ledger_writers(units, (*dml, claims))
