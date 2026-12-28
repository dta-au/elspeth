"""Positive production proof and mutation controls for payload transaction ownership."""

from __future__ import annotations

import ast
import textwrap
from collections.abc import Sequence

import pytest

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
    assert (_P + "row_references.py", "settle_on") in proven
    assert (_P + "store.py", "LedgerStore.register.save") in proven
    assert (_P + "store.py", "LedgerStore.record_file_failure.save") in proven
    assert (_P + "store.py", "LedgerStore.settle") not in proven
    assert (_P + "grants.py", "ShareGrants._transaction") not in proven
    assert not proven & gate._PAYLOAD_PROVISIONING_WRITERS
    assert all(path.startswith(_P) for path, _ in proven)


def _change(units: Sequence[gate.SourceUnit], path: str, before: str, after: str) -> tuple[gate.SourceUnit, ...]:
    original = next(u for u in units if u.path == path)
    assert before in original.source
    changed = gate._parse_source(path, original.source.replace(before, after, 1))
    return tuple(changed if u is original else u for u in units)


def test_file_event_requires_authority_before_save(graph: _Graph) -> None:
    units, dml = graph
    changed = _change(units, _P + "store.py", "self._authorize(conn)\n            return save(conn)", "return save(conn)")
    assert any("fence must precede the write" in issue for issue in ledger_ownership_problems(changed, dml))
    violations = gate._transaction_order_violations(changed, dml)
    assert any(
        "record_coordination_event subordinate caller" in issue and "LedgerStore.record_file_failure.save" in issue for issue in violations
    )


@pytest.mark.parametrize(
    ("module", "before", "after"),
    [
        ("uses", "conn.execute(stmt,", "other.execute(stmt,"),
        ("uses", "conn.execute(uses.insert().returning(uses)", "other.execute(uses.insert().returning(uses)"),
        ("uses", "conn.execute(uses.insert(),", "other.execute(uses.insert(),"),
        ("uses", "conn.execute(stmt,", "conn.commit()\n        conn.execute(stmt,"),
        ("uses", "conn.execute(stmt,", "conn = other\n        conn.execute(stmt,"),
        ("uses", "conn.execute(stmt,", "with db.write_connection() as other:\n            conn.execute(stmt,"),
        ("uses", "def write_uses_on(conn: Connection", "def write_uses_on(other: Connection"),
        ("admission", "write_uses_on(conn, facts, new_run=True)", "write_uses_on(other, facts, new_run=True)"),
        ("admission", "inherit_on(conn, admission.binding,", "inherit_on(other, admission.binding,"),
        ("inheritance", "conn.execute(uses.insert()", "other.execute(uses.insert()"),
        ("member", "existing=True", "existing=False"),
        ("runtime", "existing=True", "existing=False"),
        ("row_references", "write_uses_on(conn, facts)", "write_uses_on(other, facts)"),
        ("row_references", "write_uses_on(conn, facts)", "conn.commit()\n                write_uses_on(conn, facts)"),
        ("row_references", "if rollback_owner:", "if True:"),
        ("row_references", "conn.rollback()", "other.rollback()"),
        ("row_references", "with conn.begin_nested() if", "with other.begin_nested() if"),
        ("store", "from functools import partial", "from foreign import partial"),
        ("store", "from elspeth.core.landscape.run_coordination_repository import", "from foreign import"),
        ("store", "from elspeth.core.payload_ledger.durability import durable_phase", "from foreign import durable_phase"),
        ("store", "write_uses_on(conn, facts)", "write_uses_on(other, facts)"),
        ("store", "write_uses_on(conn, facts)", "conn.commit()\n            write_uses_on(conn, facts)"),
        ("store", "def save(conn: Connection)", "def save(other: Connection)"),
        ("store", "self.settle(save, confirmed,", "self.settle(save, other,"),
        ("store", "return save(conn)", "return save(other)"),
        ("store", "return save(conn)", "conn.commit()\n            return save(conn)"),
        ("store", "partial(_transaction, self.db,", "partial(_transaction, other.db,"),
        ("store", "body=fenced,", "body=other,"),
        ("store", "body=fenced,", "body=lambda conn: fenced(conn),"),
        ("store", "confirm=confirmed,", "confirm=fenced,"),
        ("store", "with defer_journal_delivery(", "self.later = fenced\n        with defer_journal_delivery("),
        ("grants", "write_uses_on(conn, facts)", "write_uses_on(other, facts)"),
        ("grants", "write_uses_on(conn, expected)", "write_uses_on(other, expected)"),
        ("grants", "with self._decision(confirmed) as conn:", "with self._transaction() as conn:"),
        ("rejections", "ledger.settle(save, saved)", "ledger.settle(save, other)"),
        ("rejections", "conn.execute(refusals.insert()", "other.execute(refusals.insert()"),
        ("landscape/run_lifecycle_repository", "with admit_run_on(conn,", "with admit_run_on(other,"),
        ("landscape/data_flow/tokens", "_settle_children_on(conn, prepared,", "_settle_children_on(other, prepared,"),
        ("landscape/execution/result_payloads", "settle_on(conn, self.store, page,", "settle_on(other, self.store, page,"),
        ("landscape/execution/result_payloads", "tuple(existing), prior=True", "tuple(existing), prior=False"),
        ("landscape/execution/result_payloads", "publish_on(conn, tuple(existing)", "publish_on(other, tuple(existing)"),
        ("landscape/scheduler/payloads", "settle_on(conn, self.store, page,", "settle_on(other, self.store, page,"),
        (
            "landscape/scheduler/leases",
            "scoped.publish_on(conn, prepared,",
            "conn = other\n                scoped.publish_on(conn, prepared,",
        ),
    ],
)
def test_ledger_owner_requires_exact_connection_and_opener(graph: _Graph, module: str, before: str, after: str) -> None:
    units, _ = graph
    path = (_L + module.removeprefix("landscape/") if module.startswith("landscape/") else _P + module) + ".py"
    original = next(u for u in units if u.path == path)
    changed = next(u for u in _change(units, path, before, after) if u.path == path)
    # Check the form independently of the final production inventory.
    assert not _unit_problems(original)
    assert _unit_problems(changed)


_PHASE = """
from sqlalchemy import Connection
from elspeth.core.payload_ledger.durability import durable_phase

def owner(db, deadline, opener, check):
    def body(conn: Connection) -> int:
        return write_on(conn)

    return durable_phase(db, deadline, transaction=opener, body=body, confirm=check)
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
        ("transaction=opener, body=body, confirm=check", '**{"transaction": opener, "body": body, "confirm": check}'),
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
            "    for _ in range(2):\n        durable_phase(db, deadline, transaction=opener, body=body, confirm=check)\n    return other(",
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


@pytest.mark.parametrize(
    "source",
    [
        "from elspeth.core.payload_ledger.uses import write_uses_on as write\ndef unexpected(conn): write(conn, facts)",
        "from elspeth.core.payload_ledger import inheritance as owner\ndef unexpected(conn): owner.inherit_on(conn,binding,run,parent)",
        "from elspeth.core.payload_ledger.admission import admit_run_on\ndef unexpected(): return admit_run_on",
        "import elspeth.core.payload_ledger.uses as ledger\ndef unexpected(conn): ledger.write_uses_on(conn, facts)",
        "from elspeth.core.payload_ledger import row_references\ndef unexpected(conn): return partial(row_references.settle_on, conn)",
        "from elspeth.core.payload_ledger.uses import write_uses_on as exported\n__all__ = ['exported']",
        "from elspeth.core.payload_ledger.uses import *\ndef unexpected(conn): write_uses_on(conn, facts)",
        "def unexpected(conn): prepared.publish_on(conn)",
        "def unexpected(conn): prepared.publish_rotations_on(conn)",
    ],
)
def test_unknown_caller_or_callable_escape_requires_review(source: str) -> None:
    assert _unit_problems(gate._parse_source("src/elspeth/web/extra.py", source))


def test_ledger_requires_one_unconditional_definition(graph: _Graph) -> None:
    units, _ = graph
    unit = next(u for u in units if u.path == _P + "uses.py")
    original, marker, body = unit.source.partition("def write_uses_on(")
    assert marker
    assert not _unit_problems(unit)
    operation = marker + body
    conditional = original + "if False:\n" + textwrap.indent(operation, "    ")
    assert _unit_problems(gate._parse_source(unit.path, conditional))
    assert _unit_problems(gate._parse_source(unit.path, unit.source + "\n" + operation))


def test_ledger_owner_rejects_missing_or_repeated_evidence(graph: _Graph) -> None:
    units, dml = graph
    writes = next(s for s in dml if s.path == _P + "uses.py" and s.symbol == "write_uses_on")
    grants = next(u for u in units if u.path == _P + "grants.py")
    assert ledger_ownership_problems(tuple(u for u in units if u is not grants), dml) == ("incomplete ledger sources",)
    assert ledger_ownership_problems((*units, grants), dml) == ("duplicate source unit",)
    assert ledger_ownership_problems(units, tuple(s for s in dml if s is not writes)) == ("ledger DML does not match source",)
    assert ledger_ownership_problems(units, (*dml, writes)) == ("ledger DML does not match source",)
